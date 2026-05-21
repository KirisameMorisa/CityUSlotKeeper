"""All UUIDs and protocol constants extracted from the booking platform.

These come from network traces of the Ember SPA at booking.cityu.edu.hk
(captured in spike/login.har and CityU-Booking/booking_rest.py:33-49).
"""

# Booking API host (Azure HK)
API_BASE = "https://cyon-hk-v4-api-d2-01.azurewebsites.net"
APP_BASE = "https://booking.cityu.edu.hk"
APP_LOGIN_URL = f"{APP_BASE}/"
APP_LANDING_PATH = "/app/booking-types"

# Long-lived UUIDs for the Library Study Area booking type
BOOKING_TYPE_ID = "ccf058fe-ccd7-4da6-b8e0-7be52520d640"
RESOURCE_RESTRICTION_ID = "32889057-179f-42cf-babe-eece0adf6df7"
BOOKING_FORM_ID = "252500a5-8ad6-4e70-9eaf-bfdf3113382a"
FORM_SECTION_REMARKS_ID = "bbfb65f7-b1f6-4fd9-95d1-19467b33cafc"
FORM_FIELD_REFERENCE_ID = "2b933b1a-3e2f-43c8-82fe-03a6d0ab66bb"
FORM_FIELD_CONFIRM_ID = "e41a9110-bd51-42e8-858f-c52d62021211"

# Static reference field values (read-only, just echo the platform's defaults)
FORM_REFERENCE_VALUES = (
    "https://widget3.ad.cityu.edu.hk/RB/cscws_booking_eg.jpg",
    " \"1\" - Project       ,      \"2\" - Study       ,      \"3\" - Others",
)

# Resource UUIDs (Study Carrels in CityU library)
RESOURCE_119 = "95f60c1e-f037-438f-afb0-5ed187145908"
RESOURCE_113 = "03b16231-f374-4981-8cd2-9ea07103a02e"
RESOURCE_114 = "7b33d6fb-273c-4957-afa0-a05637bf6138"
RESOURCE_115 = "b0b8a09c-8658-4c8b-a985-ce60cff23727"

RESOURCE_NAME_BY_ID = {
    RESOURCE_119: "Study Carrel - 119",
    RESOURCE_113: "Study Carrel - 113",
    RESOURCE_114: "Study Carrel - 114",
    RESOURCE_115: "Study Carrel - 115",
}

# JWT lives in localStorage under this key (the value is JSON;
# the access token is in `.access_token`)
JWT_STORAGE_KEY = "scientia-session-authorization"

# Reserved-owner markers: Owner field strings that mean "platform-blocked"
# (rather than booked by a normal user)
RESERVED_OWNER_MARKERS = ("Reserved", "reserved", "libemt")

# HTTP defaults
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)

# Keyring service names
KEYRING_SERVICE_AUTH = "csk"
KEYRING_SERVICE_EMAIL = "csk-email"
