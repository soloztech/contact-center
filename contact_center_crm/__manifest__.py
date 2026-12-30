{
    "name": "Central de Atendimento - CRM",
    "version": "16.0.0.36.0",
    "development_status": "Alpha",
    "category": "Productivity/Discuss",
    "license": "AGPL-3",
    "depends": ["contact_center_ui", "crm"],
    "data": ["security/ir.model.access.csv", "views/actions.xml"],
    "assets": {
        "web.assets_backend": [
            "contact_center_crm/static/src/lead_panel.js",
            "contact_center_crm/static/src/lead_panel.xml",
            "contact_center_crm/static/src/history.js",
            "contact_center_crm/static/src/history.xml",
        ],
    },
    "auto_install": False,
    "installable": True,
}
