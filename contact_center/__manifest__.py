{
    "name": "Central de Atendimento",
    "version": "18.0.0.34.3",
    "development_status": "Alpha",
    "category": "Productivity/Discuss",
    "license": "AGPL-3",
    "author": "Contact Center Contributors",
    "depends": ["mail"],
    "data": [
        "security/groups.xml",
        "security/ir.model.access.csv",
        "views/config.xml",
        "views/quick_reply.xml",
        "views/retention.xml",
        "views/technical.xml",
    ],
    "application": True,
    "uninstall_hook": "uninstall_hook",
}
