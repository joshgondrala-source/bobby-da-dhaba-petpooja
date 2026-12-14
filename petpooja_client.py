"""
HTTP client for PetPooja's Dine-In Orders API — the flow confirmed directly
with PetPooja's integration contact (Ajaysinh Solanki, Dec 2025) for Bobby
Da Dhaba's QR table-ordering use case.

This replaces an earlier client built against the generic "PetpoojaOnlineOrdering
APIs V2.1.0" family. That generic API has two problems for our use case, both
confirmed in writing by PetPooja: (1) each save_order call is billed as a
SEPARATE bill — no way to compile multiple ordering rounds per table into one
final bill, and (2) it has no settlement/"bill paid" signal at all, only
kitchen-progress states. The dedicated Dine-In API below solves both:
  - Every KOT for the same table shares one `parent_order_id`, so PetPooja
    compiles all of a table's KOTs into a single final bill.
  - PetPooja confirmed the "Table Close" callback (/close) fires even when
    the manager settles a bill entirely manually in POS with no API call
    from us — this is our real "clear the table" signal. We never poll and
    never call request_bill/bill_settlement ourselves.

Exact field names below come from PetPooja's full "DineIn Orders API" reference
doc (received Dec 2026 along with real sandbox credentials for RID 336224 /
outlet r7fxtukghi). `parent_order_id` is a THIRD-PARTY-generated session id —
confirmed by that doc ("Third-party identifier representing the complete
dine-in session") — so we invent it ourselves (see app.push_kot_to_petpooja())
rather than reusing anything PetPooja returns. Until the PETPOOJA_* env vars
below are set, is_configured() returns False and orders are simply recorded
as PENDING locally instead of calling out.
"""

import os
import requests


class PetPoojaError(Exception):
    """Raised when PetPooja credentials are missing or a call fails."""


class PetPoojaClient:
    def __init__(self):
        # Auth/identity fields — shared across PetPooja's partner APIs.
        self.app_key = os.environ.get("PETPOOJA_APP_KEY")
        self.app_secret = os.environ.get("PETPOOJA_APP_SECRET")
        self.access_token = os.environ.get("PETPOOJA_ACCESS_TOKEN")
        self.rest_id = os.environ.get("PETPOOJA_REST_ID")
        # outlet_id/platform_id/platform_name are required top-level fields
        # in the Dine-In save_order payload (per the PDF) — PetPooja issues
        # these during onboarding, separate from rest_id.
        self.outlet_id = os.environ.get("PETPOOJA_OUTLET_ID")
        self.platform_id = os.environ.get("PETPOOJA_PLATFORM_ID", "")
        self.platform_name = os.environ.get("PETPOOJA_PLATFORM_NAME", "Bobby Da Dhaba QR Ordering")

        # Save-KOT endpoint — confirmed URL from the Dine-In API PDF. Can be
        # overridden via env var once sandbox/production URLs are shared.
        self.save_order_url = os.environ.get(
            "PETPOOJA_SAVE_ORDER_URL", "https://ordgendineincb.petpooja.com/save_order/"
        )

    def is_configured(self):
        return bool(self.app_key and self.app_secret and self.access_token and self.rest_id and self.outlet_id)

    def _auth_headers(self):
        # Confirmed empirically against the sandbox (Dec 2026): save_order
        # accepts requests with no auth fields at all (outlet_id alone
        # identified the restaurant) and also accepted these headers
        # unchanged. The menu-fetch endpoint (thirdparty_fetch_dinein_menu)
        # confirmed requires these exact hyphenated field names, but in the
        # JSON body rather than headers. Sending them as headers here too is
        # a safe default for save_order until/unless PetPooja says otherwise.
        return {
            "app-key": self.app_key,
            "app-secret": self.app_secret,
            "access-token": self.access_token,
        }

    def save_kot(self, kot_payload, timeout=15):
        """
        Pushes one ordering round (KOT) for a table to PetPooja via save_order.
        `kot_payload` must already be built by app.build_dinein_kot_payload(),
        which already includes our self-generated parent_order_id. Returns
        the raw JSON response, expected to include PetPooja's own
        `order_id` for this KOT (informational — not reused as our
        parent_order_id) and `acceptance_mode` ("AUTO" or "MANUAL").
        """
        if not self.is_configured():
            raise PetPoojaError(
                "PetPooja credentials are not set. Configure PETPOOJA_APP_KEY, "
                "PETPOOJA_APP_SECRET, PETPOOJA_ACCESS_TOKEN, PETPOOJA_REST_ID "
                "and PETPOOJA_OUTLET_ID."
            )

        try:
            response = requests.post(
                self.save_order_url,
                json=kot_payload,
                headers=self._auth_headers(),
                timeout=timeout,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            raise PetPoojaError(f"Failed to push KOT to PetPooja: {exc}") from exc

        return response.json()
