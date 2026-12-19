# kplex test suite

Black-box functional tests for kplex. They need Python 3.7+ (standard library
only) and run on macOS and Linux.

    make test                      # builds kplex, then runs every test
    python3 tests/test_kplex.py -v
    python3 tests/test_kplex.py -k Filters        # one class
    python3 tests/test_kplex.py TagBlocks.test_srctag_input

## What is covered

| Class | Checks |
|---|---|
| `TransportMatrix` | Every input variant to every output variant (64 tests): tcp server, tcp client, udp unicast, udp multicast, udp broadcast, file, pty master, pty slave. Includes TAG-block stripping on every input type and CR LF output on non-file outputs. |
| `Bidirectional` | `direction=both` for each type except udp unicast: input reaches other outputs, other inputs reach it, and nothing loops back (plus `loopback=yes`, several tcp clients, multicast ignoring its own output, `device=` on multicast output). |
| `FileInterface` | Regular files, stdin/stdout, `eol=`, `append=`, configuration file. |
| `TagBlocks` | Input TAG blocks stripped (single, chained, escaped, all parameter codes, TAG-only lines, over-long blocks). Output `srctag=yes/input/no`, `timestamp=s/ms`, combined blocks, TAG checksums, and TAG output on every output type. |
| `Filters` | `ifilter`/`ofilter` allow, deny and limit rules, wildcards, `all`, rule order, `%source` rules, proprietary and `!AIVDM` sentences, filters on bi-directional interfaces, tcp server connections inheriting filters, invalid filter specs. |
| `Preamble` | `preamble=` on serial and slave pty interfaces for each direction (sent before any data, write access on input-only interfaces), escape sequences, tcp client preamble, and rejection of invalid preambles and of `preamble=` on master ptys and other types. |
| `Catalogues` | Message catalogues in `msg/`: catgets ids are unique in the code, `msg/en` matches the code, every catalogue has the same messages as `msg/en` with the same printf conversions and newlines, and each compiles with `gencat` and is used by kplex at run time (skipped without `gencat`). |
| `SerialSetup` | Serial and slave pty interfaces turn off software and hardware flow control without clearing unrelated line settings. |

Gofree and the deprecated broadcast, bcast, multicast and mcast interface
types are not tested. Serial interfaces are tested only through `Preamble`
and `SerialSetup`, using a pty in place of a serial device.

## Valgrind

If `valgrind` is on the PATH, every kplex process runs under it. Any memory
error or definitely-lost leak fails the test that started that process.
With valgrind older than 3.9, errors inside system libraries are
suppressed because those versions misreport them on current systems.
Timeouts are scaled up to allow for the slowdown. Set `KPLEX_NO_VALGRIND=1`
to turn this off.

## Environment

* `KPLEX`: the kplex binary to test (default `../kplex`).
* `KPLEX_TEST_IFACE`: the system interface for broadcast (and, on Linux,
  multicast) tests. By default the first up, broadcast-capable interface
  that has an IPv4 address is used.

## Network notes

* Broadcast tests send real broadcast datagrams on the chosen interface's
  LAN, using random high ports. They are skipped if no broadcast-capable
  interface is found.
* Multicast uses `239.255.x.y` groups with TTL 1. kplex is pointed at the
  loopback interface when that interface supports multicast (macOS `lo0`).
  Linux `lo` usually lacks the MULTICAST flag and kplex rejects it, so there
  the first multicast-capable interface is used instead.
* Because kplex turns off multicast loopback on bi-directional multicast
  interfaces, the output side of such an interface can't be observed on a
  single host. Only its input side, and the fact that it ignores its own
  transmissions, are tested.
