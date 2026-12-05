"""OpenAPI (drf-spectacular): the API key appears as a Bearer scheme, so Swagger's "Authorize" takes a pdk_… key."""
from drf_spectacular.extensions import OpenApiAuthenticationExtension


class ApiKeyScheme(OpenApiAuthenticationExtension):
    target_class = "apps.api.auth.ApiKeyAuthentication"
    name = "kunciApi"

    def get_security_definition(self, auto_schema):
        return {"type": "http", "scheme": "bearer", "bearerFormat": "pdk_…",
            "description": "Kunci API dari Pengaturan › API, dikirim sebagai `Authorization: Bearer pdk_…`."}
