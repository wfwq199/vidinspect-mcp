"""Offline Python processes, including test subprocesses."""
import sys
import ipaddress

def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname"):
        host = args[1][0] if event == "socket.connect" else args[0]
        if host in (None, "", "localhost"):
            return
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass
        raise OSError("offline test: external network blocked")

sys.addaudithook(offline)
