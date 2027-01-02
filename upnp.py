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


def close_own_port(router, port):
    """Close the port only if it was opened by this app on this computer."""
    mapping = router.getspecificportmapping(port, "TCP")
    if mapping and mapping[0] == router.lanaddr and mapping[2] == DESCRIPTION:
        close_port(router, port)
