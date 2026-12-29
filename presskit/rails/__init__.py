from .itchio import ItchioRail
from .pixelfed import PixelfedRail

ALL = [PixelfedRail, ItchioRail]


def by_name(name):
    for cls in ALL:
        if cls.name == name:
            return cls()
    return None
