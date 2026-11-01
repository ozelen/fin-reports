import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

KEY = ec.generate_private_key(ec.SECP256R1())
PUB = KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def token(**claims):
    return jwt.encode({"iss": "https://app.zelen.uk", "aud": "fin", "exp": 9999999999, "email": "o@zelen.uk", **claims}, KEY, algorithm="ES256")


@override_settings(APP_JWT_PUBLIC_KEY=PUB)
class AppTokenAuthenticationTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_valid_token_maps_to_user_by_email(self):
        user = get_user_model().objects.create_user("ozelen", email="o@zelen.uk", password="x")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token()}")
        r = self.client.get("/api/accounts/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.wsgi_request.user, user)

    def test_unknown_email_gets_a_user(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token(email='new@zelen.uk')}")
        self.assertEqual(self.client.get("/api/accounts/").status_code, 200)
        self.assertTrue(get_user_model().objects.filter(username="new@zelen.uk").exists())

    def test_wrong_audience_or_key_rejected(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token(aud='fit')}")
        self.assertEqual(self.client.get("/api/accounts/").status_code, 401)
        other = jwt.encode({"iss": "https://app.zelen.uk", "aud": "fin", "exp": 9999999999, "email": "o@zelen.uk"}, ec.generate_private_key(ec.SECP256R1()), algorithm="ES256")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {other}")
        self.assertEqual(self.client.get("/api/accounts/").status_code, 401)

    def test_foreign_issuer_falls_through_to_simplejwt(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token(iss='https://elsewhere')}")
        self.assertEqual(self.client.get("/api/accounts/").status_code, 401)


@override_settings(APP_JWT_PUBLIC_KEY=PUB, MEDIA_ROOT="/tmp/claude-501-fin-media")
class ReceiptCreateTests(TestCase):
    def test_upload_queues_receipt(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from core.models import Receipt

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token()}")
        r = client.post("/api/receipts/", {"file": SimpleUploadedFile("mercadona.jpg", b"\xff\xd8\xff" + b"0" * 100, "image/jpeg"), "kind": "invoice"}, format="multipart")
        self.assertEqual(r.status_code, 201, r.content)
        receipt = Receipt.objects.get(id=r.json()["id"])
        self.assertEqual((receipt.kind, receipt.source), ("invoice", "web"))


@override_settings(APP_JWT_PUBLIC_KEY=PUB, MEDIA_ROOT="/tmp/claude-501-fin-media")
class UploadAccountTests(TestCase):
    def test_unknown_account_is_an_error_not_a_fallback(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from core.models import Account, Upload

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token()}")
        user = get_user_model().objects.create_user("o@zelen.uk", email="o@zelen.uk", password="x")
        mine = Account.objects.create(owner=user, name="Monobank Black", kind="bank", currency="EUR")
        csv = b"Date,Description,Amount,Currency\n2026-11-02,Mercadona,-23.50,EUR\n"
        r = client.post("/api/uploads/", {"file": SimpleUploadedFile("s.csv", csv, "text/csv"), "account": mine.id + 99}, format="multipart")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(Upload.objects.count(), 0)
        r = client.post("/api/uploads/", {"file": SimpleUploadedFile("s.csv", csv, "text/csv"), "account": mine.id}, format="multipart")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["account_label"], "Monobank Black")
