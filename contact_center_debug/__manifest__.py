{
    "name": "Contact Center - Webhook Debug",
    "summary": "Diagnóstico opcional de webhooks WAHA para desenvolvimento",
    "version": "18.0.0.27.0",
    "development_status": "Alpha",
    "license": "AGPL-3",
    "author": "Contact Center Contributors",
    "category": "Technical",
    "depends": ["contact_center_waha"],
    "data": [
        "security/access.xml",
        "security/ir.model.access.csv",
        "views/debug.xml",
        "data/cron.xml",
    ],
    "installable": True,
}
