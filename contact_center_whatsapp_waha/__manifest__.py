{
    "name": "Central de Atendimento - WAHA",
    "version": "16.0.0.34.5",
    "development_status": "Alpha",
    "category": "Productivity/Discuss",
    "license": "AGPL-3",
    "author": "Contact Center Contributors",
    "depends": ["contact_center", "web"],
    "uninstall_hook": "uninstall_hook",
    "assets": {
        "web.assets_backend": [
            "contact_center_whatsapp_waha/static/src/groups.js",
            "contact_center_whatsapp_waha/static/src/groups.xml",
            "contact_center_whatsapp_waha/static/src/groups.scss",
        ]
    },
    "data": [
        "security/groups.xml",
        "security/ir.model.access.csv",
        "views/config.xml",
        "views/technical.xml",
    ],
}
