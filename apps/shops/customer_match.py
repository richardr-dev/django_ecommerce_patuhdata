"""Which customer a row of a file is: the one rule every import uses (Impor pelanggan, the sales sheet).

A phone number in any spelling first (0812-1212-3111, +62 812 1212 3111 and 6281212123111 are one), then name and
address together, then, where the import allows it, the name alone. Names and addresses are compared without case,
dots, commas or extra spaces, so "H. Aman SP" is "H Aman SP"."""
import re

from .models import Customer


def phone_key(phone):
    """Digits only, +62 / 62 as 0. Fewer than 9 digits, or a masked number (08**...), is no key."""
    text = str(phone or "")
    if "*" in text:
        return ""
    digits = re.sub(r"\D", "", text)
    if digits.startswith("62"):
        digits = "0" + digits[2:]
    return digits if len(digits) >= 9 else ""


def text_key(text):
    """A name or address as compared: lower case, letters and digits only, single spaces."""
    return " ".join(re.sub(r"[^\w]+", " ", str(text or "").casefold()).split())


def by_phone(store, phone):
    """The company's customer with this phone number in any spelling, or None."""
    key = phone_key(phone)
    rows = Customer.objects.filter(store=store).exclude(phone="").order_by("pk").values_list("pk", "phone") if key else ()
    found = next((pk for pk, text in rows if phone_key(text) == key), None)
    return Customer.objects.get(pk=found) if found else None


class Matcher:
    """The company's customers indexed once; ``add`` keeps the index current as an import makes new ones."""

    def __init__(self, store, customers=None):
        self.by_phone, self.by_name_address, self.by_name = {}, {}, {}
        for customer in Customer.objects.filter(store=store).order_by("pk") if customers is None else customers:
            self.add(customer)

    def add(self, customer):
        key = phone_key(customer.phone)
        if key:
            self.by_phone.setdefault(key, customer)
        address = text_key(customer.address)
        for name in {text_key(customer.name), text_key(customer.company_name)} - {""}:
            if address:
                self.by_name_address.setdefault((name, address), customer)
            self.by_name.setdefault(name, customer)

    def find(self, name="", phone="", address="", *, by_name=True):
        """The customer this row is, or None. ``by_name=False`` never matches on the name alone (an import of the
        customer list itself, where two people may share a name)."""
        key = phone_key(phone)
        if key and key in self.by_phone:
            return self.by_phone[key]
        name, address = text_key(name), text_key(address)
        if name and address and (name, address) in self.by_name_address:
            return self.by_name_address[(name, address)]
        return self.by_name.get(name) if by_name and name else None
