import ipaddress

import miniupnpc


DESCRIPTION = "JustYeetIt"


def find_router():
    router = miniupnpc.UPnP()
    router.discoverdelay = 2000
    router.discover()
    router.selectigd()
    return router


def get_public_ip(router):
    public_ip = router.externalipaddress()
    # Behind carrier-grade or double NAT the router has no public address to share.
    if not ipaddress.ip_address(public_ip).is_global:
        raise OSError("The router does not have a public IP address")
    return public_ip


def open_port(router, port):
    router.addportmapping(port, "TCP", router.lanaddr, port, DESCRIPTION, "")


def close_port(router, port):
    try:
        router.deleteportmapping(port, "TCP")
    except Exception as e:
        # Already gone, for example because the router restarted.
        if "NoSuchEntryInArray" not in str(e):
            raise


def close_own_port(router, port, known_open=False):
    """Close the port only if it was opened by this app on this computer.

    Raise if the router cannot tell. Pass known_open if this app did open it, so
    that an empty lookup is not taken as proof that it is closed.
    """
    mapping = router.getspecificportmapping(port, "TCP")
    if not mapping:
        # None means either no mapping or a failed request, so check that the
        # router responds (this raises if not) and ask again.
        router.externalipaddress()
        mapping = router.getspecificportmapping(port, "TCP")
    if not mapping and known_open:
        close_port(router, port)  # Unlike a lookup, this reports a missing mapping.
    elif mapping and mapping[0] == router.lanaddr and mapping[2] == DESCRIPTION:
        close_port(router, port)
