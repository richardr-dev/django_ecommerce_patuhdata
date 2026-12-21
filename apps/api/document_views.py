"""/books/api/v1/documents/ and /credits/: read a supplier invoice or receipt by OCR through the API.

The only endpoint that writes: ``documents/read/`` stores the file and what was read, and takes one credit per page
(``billing/credits.py``); it books nothing. Data group ``dokumen``. No credit left: 402.
"""
from drf_spectacular.utils import OpenApiTypes, extend_schema, inline_serializer
from rest_framework import exceptions, serializers, status, viewsets
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounting import document_reader
from apps.accounting.models import DocumentScan
from apps.billing import credits

from .views import Scoped, listing


class NoCredit(exceptions.APIException):
    status_code = status.HTTP_402_PAYMENT_REQUIRED
    default_detail = "Kredit baca dokumen tidak cukup."
    default_code = "no_credit"


class DocumentScanSerializer(serializers.ModelSerializer):
    bill = serializers.SerializerMethodField()

    class Meta:
        model = DocumentScan
        fields = ["id", "name", "pages", "credits", "status", "source", "result", "error", "bill", "created_at"]

    def get_bill(self, obj) -> dict | None:
        if not obj.bill_id:
            return None
        return {"id": str(obj.bill_id), "number": obj.bill.number, "total": str(obj.bill.total)}


@listing("Baca dokumen", "Dokumen yang dibaca otomatis (OCR)")
class DocumentViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    scope = "dokumen"
    serializer_class = DocumentScanSerializer

    def get_queryset(self):
        rows = DocumentScan.objects.filter(store=self.store).select_related("bill")
        if self.param("status"):
            rows = rows.filter(status=self.param("status"))
        return rows


CREDITS = inline_serializer("KreditDokumen", {"balance": serializers.IntegerField(),
    "allowance": serializers.IntegerField(), "monthly_left": serializers.IntegerField(),
    "used_month": serializers.IntegerField()})


class ReadDocumentView(Scoped, APIView):
    scope = "dokumen"
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(tags=["Baca dokumen"], summary="Baca tagihan atau nota (foto/PDF) — memakai kredit",
        description="Kirim `file` (multipart): PDF, JPG, PNG atau WebP, maks. 10 MB dan 10 halaman. Satu halaman "
            "memakai satu kredit; halaman kosong dilewati; `pages` (opsional, mis. `1` atau `1-2,4`) membaca halaman itu "
            "saja; file yang sama tidak dihitung dua kali. Tidak membukukan apa pun: tagihan dibuat "
            "setelah diperiksa di halaman Baca tagihan otomatis.",
        request={"multipart/form-data": {"type": "object", "properties": {"file": {"type": "string",
            "format": "binary"}, "pages": {"type": "string", "example": "1-2"}}, "required": ["file"]}},
        responses={201: DocumentScanSerializer, 200: DocumentScanSerializer, 402: OpenApiTypes.OBJECT})
    def post(self, request):
        before = DocumentScan.objects.filter(store=self.store).count()
        try:
            scan = document_reader.read(self.store, request.FILES.get("file"), source="api",
                pick=request.data.get("pages", ""))
        except credits.NoCredit as error:
            raise NoCredit(str(error)) from None
        except (document_reader.ReaderError, credits.CreditError) as error:
            raise exceptions.ValidationError({"file": str(error)}) from None
        fresh = DocumentScan.objects.filter(store=self.store).count() > before
        return Response(DocumentScanSerializer(scan).data, status=status.HTTP_201_CREATED if fresh
            else status.HTTP_200_OK)


class CreditsView(Scoped, APIView):
    scope = "dokumen"

    @extend_schema(tags=["Baca dokumen"], summary="Sisa kredit baca dokumen", responses=CREDITS)
    def get(self, request):
        found = credits.summary(self.store)
        return Response({key: found[key] for key in ("balance", "allowance", "monthly_left", "used_month")})
