class PermissionManager:

    def __init__(self):
        self.permissions = {
            "guest": [
                "converse"
            ],

            "user": [
                "converse",
                "read_memory",
                "read_projects"
            ],

            "owner": [
                "converse",
                "read_memory",
                "write_memory",
                "use_tools",
                "configure",
                "read_projects",
                "manage_projects",
                "critical_operations"
            ],

            "system": [
                "critical_operations"
            ]
        }

    def has_permission(self, role, permission):

        if role not in self.permissions:
            return False

        return permission in self.permissions[role]
