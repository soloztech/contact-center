{
    "name": "Contact Center - WAHA",
    "version": "16.0.0.29.0",
    "development_status": "Alpha",
    "category": "Productivity/Discuss",
    "license": "AGPL-3",
    "author": "Contact Center Contributors",
    "depends": ["contact_center", "web"],
    "assets": {
        "web.assets_backend": [
            "contact_center_waha/static/src/groups.js",
            "contact_center_waha/static/src/groups.xml",
            "contact_center_waha/static/src/groups.scss",
        ]
    },
    "data": [
        "security/groups.xml",
        "security/ir.model.access.csv",
        "views/config.xml",
        "views/technical.xml",
    ],
}
