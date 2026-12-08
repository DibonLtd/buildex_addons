{
    "name": "Airtime Disbursement Platform - Public API",
    "summary": "Public REST API (disbursements, wallet, webhooks) with API-key auth, "
                "idempotency, and DB-backed rate limiting.",
    "version": "18.0.1.3.0",
    "category": "Operations",
    "author": "Dibon",
    "maintainer": "Dibon",
    "website": "https://dibon.co.ke",
    "support": "abiwott@dibon.co.ke",
    "license": "OPL-1",
    "depends": ["oa_airtime"],
    "data": [
        "security/ir.model.access.csv",
        "data/oa_api_scope_data.xml",
        "data/ir_cron_webhook_dispatch.xml",
        "views/oa_api_key_views.xml",
        "views/portal_api_templates.xml",
    ],
    "images": ["static/description/banner.png"],
    "installable": True,
    "application": False,
}
