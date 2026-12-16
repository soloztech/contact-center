{
    "name": "Contact Center - Inbox",
    "summary": "Caixas de atendimento, participantes e histórico de conversas",
    "version": "16.0.1.0.0",
    "category": "Productivity/Discuss",
    "license": "AGPL-3",
    "depends": ["contact_center"],
    "data": ["views/menu.xml"],
    "assets": {
        "web.assets_backend": [
            "contact_center_ui/static/src/inbox.js",
            "contact_center_ui/static/src/inbox.xml",
            "contact_center_ui/static/src/inbox.scss",
        ],
    },
    "installable": True,
}
