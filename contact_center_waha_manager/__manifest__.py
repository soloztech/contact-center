{
    "name": "Central de Atendimento - Gestão de sessões WAHA",
    "summary": "Provisionamento e pareamento delegado de sessões GOWS",
    "version": "18.0.0.37.0",
    "development_status": "Alpha",
    "category": "Productivity/Discuss",
    "installable": True,
    "license": "AGPL-3",
    "author": "Contact Center Contributors",
    "depends": ["contact_center_whatsapp_waha", "web"],
    "data": ["views/config.xml"],
    "assets": {
        "web.assets_backend": [
            "contact_center_waha_manager/static/src/pairing.js",
            "contact_center_waha_manager/static/src/pairing.xml",
            "contact_center_waha_manager/static/src/pairing.scss",
        ],
    },
}
