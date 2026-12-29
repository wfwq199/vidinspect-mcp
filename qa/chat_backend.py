"""Child process for test_chat_https. Only synthetic inputs and loopback sockets."""
import os
from pathlib import Path
import shutil
import socket
from subprocess import CompletedProcess
import sys
import time

from video_mcp import server, security, url_fetcher
from video_mcp.media import default_command_runner


def fixture_command(argv):
    if argv[0] != "yt-dlp":
        return default_command_runner(argv)
    assert "--cookies-from-browser" not in argv and "--proxy" in argv and "-f" in argv
    assert argv[-1].startswith("https://www.bilibili.com/video/BV")
    with Path("attempts").open("a") as counter:
        counter.write("1\n")
    if "?p=2" in argv[-1]:
        deadline = time.monotonic() + 15
        while not Path("release").exists():
            if time.monotonic() > deadline:
                raise TimeoutError("fixture")
            time.sleep(.05)
    path = Path(argv[argv.index("-o") + 1])
    shutil.copyfile("fixture.mp4", path)
    suffix = "_p2" if "?p=2" in argv[-1] else ""
    return CompletedProcess(argv, 0, "BV1aB3cD5eF7" + suffix + '\t[{"acodec":"mp4a.40.2"}]', "")


if __name__ == "__main__":
    assert Path("fixture.mp4").is_file()
    security._default_dns_resolver = lambda host, port: [(socket.AF_INET, 1, 6, "", ("93.184.216.34", port))]
    url_fetcher.validate_outbound_redirects = lambda url: url
    real = server.VideoMCPService
    server.VideoMCPService = lambda settings: real(settings, runner=fixture_command)
    raise SystemExit(server.main(["--transport", "streamable-http", "--host", "127.0.0.1",
                                 "--path", sys.argv[3], "--port", sys.argv[1], *(["--local-http-port", sys.argv[2]] if sys.argv[2] else []),
                                 "--stateless-http", "--json-response", "--disable-local-files"]))
