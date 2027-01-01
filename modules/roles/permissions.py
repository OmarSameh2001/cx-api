class PermissionKey:
    # Permissions an organisation role can hold. Platform administration
    # (organisations, tenants, this catalogue itself) is deliberately absent:
    # it is gated by Employee.is_platform_admin, never by a role.
    RESOURCES = [
        "customers",
        "employees",
        "units",
        "forms",
        "submissions",
        "assignments",
        "roles",
        "audit",
        # answer lists for picker questions (T2.10.10)
        "lookup_lists",
        # kiosk tablets at branches (T2.10.18)
        "kiosks",
        # connections to outside systems such as Odoo (T2.10.20); only the
        # admin role holds them until the admin grants them to another
        "connectors",
        # workflows (E3.3); only the admin role holds them until the admin
        # grants them to another
        "workflows",
        # data tables (T3.4.5); who reaches a table's rows is also in its definition
        "data_tables",
        # dashboards (E3.8); whose responses a chart shows is the results rule
        "dashboards",
        # data from outside for dashboards (E4.6); only the admin role holds
        # them until the admin grants them to another
        "datasets",
    ]

    ACTIONS = [
        "read",
        "create",
        "update",
        "delete",
    ]

    # Resources that don't take every action. The audit log is written by
    # the app itself, never through the API, so it can only be read.
    RESOURCE_ACTIONS: dict[str, list[str]] = {
        "audit": ["read"],
        # creating one needs update, and one is retired, never deleted. publish
        # decides what runs, so it's apart from editing the draft
        "workflows": ["read", "update", "publish"],
        # creating one needs update
        "data_tables": ["read", "update", "delete"],
        # creating one needs update
        "dashboards": ["read", "update", "delete"],
        # creating one needs update
        "datasets": ["read", "update", "delete"],
    }

    # Resources that used to be role permissions and must not be any more.
    PLATFORM_RESOURCES = ["organisations", "tenants"]
    # The Mentions module was dropped and its routers unmounted, so its
    # permissions left the catalogue too.
    DROPPED_RESOURCES = ["mentions", "keywords", "notification_rules", "notification_deliveries"]

    @classmethod
    def all_pairs(cls) -> list[tuple[str, str]]:
        return [
            (resource, action)
            for resource in cls.RESOURCES
            for action in cls.RESOURCE_ACTIONS.get(resource, cls.ACTIONS)
        ]


# Roles every organisation starts with. `None` means every permission in
# PermissionKey. The system role is the organisation admin.
DEFAULT_ROLES: list[tuple[str, bool, list[tuple[str, str]] | None]] = [
    ("admin", True, None),
    (
        "manager",
        False,
        [
            ("customers", "read"),
            ("customers", "create"),
            ("customers", "update"),
            ("employees", "read"),
            ("units", "read"),
            ("forms", "read"),
            ("forms", "create"),
            ("forms", "update"),
            ("submissions", "read"),
            ("submissions", "create"),
            ("submissions", "update"),
            # a manager's charts show their own units' responses (E3.8)
            ("dashboards", "read"),
        ],
    ),
    # Agents answer forms and see their own submissions (/submissions/mine
    # needs no permission). No submissions:read: that permission means
    # reviewing everyone's submissions, correct exam answers included.
    (
        "agent",
        False,
        [
            ("customers", "read"),
            ("forms", "read"),
        ],
    ),
]
