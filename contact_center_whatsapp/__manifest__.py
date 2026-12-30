{
    "name": "Central de Atendimento - WhatsApp",
    "version": "18.0.0.39.0",
    "license": "AGPL-3",
    "development_status": "Alpha",
    "author": "Contact Center Contributors",
    "category": "Productivity/Discuss",
    "depends": ["contact_center", "web"],
    "assets": {
        "web.assets_backend": [
            "contact_center_whatsapp/static/src/groups.js",
            "contact_center_whatsapp/static/src/groups.xml",
            "contact_center_whatsapp/static/src/groups.scss",
        ]
    },
    "data": ["security/ir.model.access.csv", "views/recovery.xml", "data/receipts.xml"],
}
