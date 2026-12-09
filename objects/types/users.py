class UserGroupType:
    QuickAccess: str = "quick-access"


class UserStatus:
    ACCOUNT_STATUS_OK = 0
    ACCOUNT_STATUS_CLOSED = 3
    ACCOUNT_STATUS_PENDING = 5
    ACCOUNT_STATUS_DISABLED = 9
    ACCOUNT_STATUS_DELETED = 10
    Valid: list[int] = [
        ACCOUNT_STATUS_OK,
        ACCOUNT_STATUS_CLOSED,
        ACCOUNT_STATUS_PENDING,
        ACCOUNT_STATUS_DISABLED,
        ACCOUNT_STATUS_DELETED,
    ]

    @classmethod
    def is_valid_status(cls, status: int) -> bool:
        return status in cls.Valid


class OnlineStatus:
    OFFLINE: int = 2
    ONLINE: int = 1


class UserRole:
    # base and local community roles
    User: int = 0
    Leader: int = 100
    Curator: int = 101
    Agent: int = 102  # Community creator/owner

    # global platform roles (altamino staff)
    AltAminoMod: int = 200  # Global moderator
    AltAminoAdmin: int = 201  # Global administrator

    # system and service accounts
    Feed: int = 253  # News feed / Notification bot
    System: int = 254  # Automated actions account

    # superusers / developers
    AltAminoStaff: int = 555  # Platform staff

    # permission groups

    # global administrative accounts
    GODS: list[int] = [
        AltAminoMod,
        AltAminoAdmin,
        AltAminoStaff,
        Feed,
        System,
        250,
        251,
    ]

    # community management
    LOCALSTAFF: list[int] = [Curator, Leader, Agent]

    # roles assignable within communities
    ALLOWED_ROLES: list[int] = [User] + LOCALSTAFF + GODS

    @classmethod
    def is_valid_role(cls, role: int) -> bool:
        """True if role is allowed; ``type(role) is int`` matters, as True == 0 and 555.0 == 555 would otherwise be stored."""
        return type(role) is int and role in cls.ALLOWED_ROLES

    @classmethod
    def is_privileged_role(cls, role: int) -> bool:
        """True if role is global or local staff."""
        return role in cls.GODS + cls.LOCALSTAFF

    @classmethod
    def is_local_staff(cls, role: int) -> bool:
        """True for local staff roles."""
        return role in cls.LOCALSTAFF

    @classmethod
    def is_local_admin(cls, role: int) -> bool:
        """True for a local community administrator (Leader or Agent)."""
        return role in (cls.Leader, cls.Agent)

    @classmethod
    def is_global_staff(cls, role: int) -> bool:
        """True for global staff roles."""
        return role in cls.GODS

    # rank for "may X act on Y" checks; service roles (250/251/253/254) have none
    STAFF_RANK = {AltAminoMod: 1, AltAminoAdmin: 2, AltAminoStaff: 3}

    @classmethod
    def staff_rank(cls, role) -> int:
        if type(role) is not int:
            return 0
        return cls.STAFF_RANK.get(role, 0)

    @classmethod
    def can_act_on(cls, actor_role, target_role) -> bool:
        """True only if the actor outranks the target (equal/unknown is refused)."""
        return cls.staff_rank(actor_role) > cls.staff_rank(target_role)
