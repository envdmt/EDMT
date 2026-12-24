from .carto import (
    make_qr
)

from .edmtmapping import (
    Map
)

__all__ = [
    "make_qr",
    "Map"
]

for _name in __all__:
    globals()[_name].__module__ = __name__
