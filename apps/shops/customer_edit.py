"""Change the details of one customer ("Ubah data"). Selling terms and tags have their own forms. Issued invoices
keep the name and address they were issued with."""
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction

from apps.tax.services import normalize_npwp

from . import customer_match
from .audit import log as audit_log
from .buyer_privacy import is_erased
from .models import Customer

FIELDS = {"name": "Nama", "company_name": "Perusahaan", "customer_code": "Nomor pelanggan", "phone": "Telepon",
          "email": "Email", "address": "Alamat", "npwp": "NPWP", "accepts_marketing": "Setuju promo"}


class CustomerError(ValueError):
    pass


def check_email(text):
    text = (text or "").strip()
    if text:
        try:
            validate_email(text)
        except ValidationError:
            raise CustomerError(f"Email “{text[:80]}” tidak lengkap. Contoh: nama@email.com.") from None
        if len(text) > 254:
            raise CustomerError("Email terlalu panjang.")
    return text


@transaction.atomic
def update_customer(store, customer_id, data, *, actor=None):
    """Save ``data`` (keys of ``FIELDS``) on one customer; returns ``(customer, labels of what changed)``."""
    customer = Customer.objects.select_for_update().get(store=store, pk=customer_id)
    if is_erased(customer):
        raise CustomerError("Data pribadi pelanggan ini sudah dihapus, jadi kartunya tidak bisa diubah.")
    new = {key: (data.get(key) or "").strip() for key in FIELDS if key != "accepts_marketing"}
    if not new["name"]:
        raise CustomerError("Nama pelanggan wajib diisi.")
    for key in ("name", "company_name", "customer_code", "phone"):
        longest = Customer._meta.get_field(key).max_length
        if len(new[key]) > longest:
            raise CustomerError(f"{FIELDS[key]} paling panjang {longest} huruf.")
    check_email(new["email"])
    try:
        new["npwp"] = normalize_npwp(new["npwp"])
    except ValueError as error:
        raise CustomerError(str(error)) from None
    others = Customer.objects.filter(store=store).exclude(pk=customer.pk)
    if new["phone"] and new["phone"] != customer.phone:
        key = customer_match.phone_key(new["phone"])
        for name, phone in others.exclude(phone="").values_list("name", "phone"):
            if phone == new["phone"] or key and customer_match.phone_key(phone) == key:
                raise CustomerError(f"Nomor {new['phone']} sudah dipakai {name}. Bila orangnya sama, gabungkan lewat "
                    "Pelanggan ganda.")
    if new["customer_code"] and new["customer_code"] != customer.customer_code:
        other = others.filter(customer_code=new["customer_code"]).first()
        if other:
            raise CustomerError(f"Nomor pelanggan {new['customer_code']} sudah dipakai {other.name}.")
    if not new["customer_code"]:
        new["customer_code"] = customer.customer_code       # a customer keeps its number; it is never emptied
    new["accepts_marketing"] = bool(data.get("accepts_marketing"))
    changed = [key for key, value in new.items() if getattr(customer, key) != value]
    if changed:
        for key in changed:
            setattr(customer, key, new[key])
        customer.save(update_fields=changed)
        # Which fields, not their old values: a buyer whose data is erased must not live on in the log.
        audit_log(store, actor, "customer.updated", customer, fields=", ".join(FIELDS[k] for k in changed))
    return customer, [FIELDS[k] for k in changed]
