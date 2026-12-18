{
    "name": "Contact Center - Inbox",
    "summary": "Caixas de atendimento, participantes e histórico de conversas",
    "version": "18.0.0.7.0",
    "development_status": "Alpha",
    "category": "Productivity/Discuss",
    "license": "AGPL-3",
    "depends": ["contact_center", "rating"],
    "data": ["views/menu.xml"],
    "assets": {
        "web.assets_backend": [
            "contact_center_ui/static/src/contact.js",
            "contact_center_ui/static/src/contact.xml",
            "contact_center_ui/static/src/contact.scss",
            "contact_center_ui/static/src/media.js",
            "contact_center_ui/static/src/media.xml",
            "contact_center_ui/static/src/inbox.js",
            "contact_center_ui/static/src/inbox.xml",
            "contact_center_ui/static/src/inbox.scss",
        ],
    },
    "installable": True,
}
