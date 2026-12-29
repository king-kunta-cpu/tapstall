from .hashnode import HashnodeRail
from .itchio import ItchioRail
from .pixelfed import PixelfedRail

ALL = [HashnodeRail, PixelfedRail, ItchioRail]


def by_name(name):
    for cls in ALL:
        if cls.name == name:
            return cls()
    return None
