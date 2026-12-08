{
    "name": "Airtime Disbursement Platform - M-Pesa Top-Ups",
    "summary": "Clients top up their wallet with an M-Pesa STK Push (Daraja); the wallet is credited "
                "automatically once Safaricom confirms the payment. Manual top-up requests stay.",
    "version": "18.0.1.0.0",
    "category": "Operations",
    "author": "Dibon",
    "maintainer": "Dibon",
    "website": "https://dibon.co.ke",
    "support": "abiwott@dibon.co.ke",
    "license": "OPL-1",
    "depends": ["oa_airtime"],
    "data": [
        "security/ir.model.access.csv",
        "data/ir_cron_data.xml",
        "views/oa_mpesa_views.xml",
        "views/portal_templates.xml",
    ],
    "installable": True,
    "application": False,
}
