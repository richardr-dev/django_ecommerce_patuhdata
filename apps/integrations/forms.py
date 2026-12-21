import re

from django import forms

from .models import StorePaymentSettings, StoreWhatsAppSettings


class PaymentSettingsForm(forms.ModelForm):
    # Secrets are write-only: left blank, the saved value is kept.
    secret_key = forms.CharField(required=False, strip=True, label="Secret key",
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        help_text="DOKU: Secret Key. Xendit: Secret API Key. Kosongkan untuk memakai yang tersimpan.")
    webhook_token = forms.CharField(required=False, strip=True, label="Token verifikasi webhook",
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        help_text="Khusus Xendit: Callback Verification Token di dashboard Xendit.")

    class Meta:
        model = StorePaymentSettings
        fields = ["bank_transfer_enabled", "bank_name", "bank_account_number", "bank_account_holder",
            "gateway", "doku_client_id", "use_platform_gateway", "invoice_online_pay"]
        widgets = {"use_platform_gateway": forms.CheckboxInput(attrs={"class": "switch",
            "role": "switch"})}
        labels = {"bank_transfer_enabled": "Terima transfer bank", "bank_name": "Nama bank",
            "bank_account_number": "Nomor rekening", "bank_account_holder": "Nama pemilik rekening",
            "gateway": "Payment gateway", "doku_client_id": "DOKU Client ID",
            "use_platform_gateway": "Terima pembayaran lewat Patuhdata (PT Patuhdata Solusi Nusantara)",
            "invoice_online_pay": "Tombol \"Bayar online\" di link invoice"}
        help_texts = {"invoice_online_pay": "Pembeli membayar invoice penjualan dengan QRIS, virtual account atau "
            "e-wallet langsung dari link invoice, lewat akun DOKU atau Xendit milik usaha Anda. Dana masuk ke akun "
            "gateway Anda dan invoice otomatis tercatat lunas (rekening \"Saldo DOKU\" / \"Saldo Xendit\" di "
            "Kas & bank).",
            "bank_transfer_enabled": "Pembeli transfer langsung ke rekening Anda, lalu Anda "
            "konfirmasi dana masuk di halaman Pesanan.",
            "gateway": "Hubungkan akun DOKU milik usaha Anda sendiri (disarankan); Xendit bila usaha Anda sudah "
                "memakainya.",
            "use_platform_gateway": "Aktifkan untuk menerima QRIS, virtual account, dan e-wallet "
                "tanpa mendaftar payment gateway sendiri; matikan kapan saja. Dana diterima PT Patuhdata Solusi "
                "Nusantara lalu ditransfer ke rekening di atas setelah pesanan diterima pembeli."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saved_gateway = self.instance.gateway
        self.fields["gateway"].choices = [(code, "DOKU (disarankan)" if code == "doku" else label)
            for code, label in self.fields["gateway"].choices]

    def clean_bank_account_number(self):
        number = re.sub(r"[\s.-]", "", self.cleaned_data["bank_account_number"])
        if number and not number.isdigit():
            raise forms.ValidationError("Nomor rekening hanya berisi angka.")
        return number

    def clean(self):
        data = super().clean()
        if data.get("bank_transfer_enabled") and not all(
                data.get(field) for field in ["bank_name", "bank_account_number", "bank_account_holder"]):
            self.add_error("bank_transfer_enabled", "Lengkapi nama bank, nomor, dan pemilik rekening.")
        if data.get("use_platform_gateway") and not all(
                data.get(field) for field in ["bank_name", "bank_account_number", "bank_account_holder"]):
            self.add_error("use_platform_gateway", "Isi rekening bank tujuan pencairan dana terlebih dahulu.")
        gateway = data.get("gateway")
        # A key saved for another gateway is useless here, so switching asks for new credentials.
        keep_saved = gateway == self.saved_gateway
        secret = data.get("secret_key") or (self.instance.secret_key if keep_saved else "")
        token = data.get("webhook_token") or (self.instance.webhook_token if keep_saved else "")
        if gateway == "doku" and not (data.get("doku_client_id") and secret):
            self.add_error("secret_key", "DOKU membutuhkan Client ID dan Secret Key.")
        if gateway == "xendit" and not (secret and token):
            self.add_error("secret_key", "Xendit membutuhkan Secret API Key dan token verifikasi webhook.")
        if data.get("invoice_online_pay") and gateway not in ("doku", "xendit"):
            self.add_error("invoice_online_pay", "Hubungkan akun DOKU dulu (bagian 2), lalu aktifkan tombol ini.")
        return data

    def save(self, commit=True):
        account = super().save(commit=False)
        if not account.gateway:
            account.doku_client_id, account.secret_key, account.webhook_token = "", "", ""
        else:
            if account.gateway != self.saved_gateway:
                account.secret_key, account.webhook_token = "", ""
            if self.cleaned_data.get("secret_key"):
                account.secret_key = self.cleaned_data["secret_key"]
            if self.cleaned_data.get("webhook_token"):
                account.webhook_token = self.cleaned_data["webhook_token"]
            if account.gateway == "xendit":
                account.doku_client_id = ""
        if commit:
            account.save()
        return account


class WhatsAppSettingsForm(forms.ModelForm):
    token = forms.CharField(required=False, strip=True, label="Token",
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        help_text="Fonnte: token perangkat (menu Device). Cloud API: access token permanen dari "
            "System User Meta. Kosongkan untuk memakai yang tersimpan.")

    class Meta:
        model = StoreWhatsAppSettings
        fields = ["provider", "phone_number_id", "template_name", "template_language",
            "seller_alert_phone", "notify_order_created", "notify_payment_received",
            "notify_shipped", "notify_delivered", "notify_cancelled"]
        labels = {"provider": "Layanan pengirim", "phone_number_id": "Phone number ID",
            "template_name": "Nama template", "template_language": "Bahasa template",
            "seller_alert_phone": "Nomor WhatsApp Anda (notifikasi pesanan baru)",
            "notify_order_created": "Pesanan dibuat: rincian dan link pembayaran",
            "notify_payment_received": "Pembayaran diterima",
            "notify_shipped": "Pesanan dikirim: kurir dan nomor resi",
            "notify_delivered": "Pesanan sampai", "notify_cancelled": "Pesanan dibatalkan"}
        help_texts = {"provider": "Pesan dikirim dari nomor WhatsApp usaha Anda sendiri.",
            "phone_number_id": "Khusus Cloud API: di Meta Business > WhatsApp > API Setup.",
            "template_name": "Khusus Cloud API: template kategori Utility yang sudah disetujui, "
                "dengan isi hanya {{1}}.",
            "template_language": "Kode bahasa template, mis. id atau en_US.",
            "seller_alert_phone": "Opsional. Anda dikabari setiap ada pesanan yang sudah dibayar."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saved_provider = self.instance.provider

    def clean_seller_alert_phone(self):
        from .whatsapp import msisdn

        phone = self.cleaned_data["seller_alert_phone"].strip()
        if phone and not msisdn(phone):
            raise forms.ValidationError("Gunakan nomor Indonesia, mis. 081234567890.")
        return phone

    def clean(self):
        data = super().clean()
        provider = data.get("provider")
        keep_saved = provider == self.saved_provider
        token = data.get("token") or (self.instance.token if keep_saved else "")
        if provider and not token:
            self.add_error("token", "Masukkan token dari layanan pengirim.")
        if provider == "cloud_api":
            for field in ("phone_number_id", "template_name"):
                if not data.get(field):
                    self.add_error(field, "Wajib untuk WhatsApp Cloud API.")
        return data

    def save(self, commit=True):
        account = super().save(commit=False)
        if not account.provider:
            account.token = ""
        else:
            if account.provider != self.saved_provider:
                account.token = ""
            if self.cleaned_data.get("token"):
                account.token = self.cleaned_data["token"]
            if account.provider == "fonnte":
                account.phone_number_id = account.template_name = ""
        if commit:
            account.save()
        return account
