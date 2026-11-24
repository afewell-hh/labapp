# BGP-unnumbered External: isolated VLAB result

Tested 2026-11-24 on a disposable five-VM local VLAB. `test.yaml` and
`return-route.yaml` are the exact YAML applied after the installed CRDs were
inspected. `external-peer.conf` is the exact FRR configuration installed on
the dedicated external VM. `verification.txt` contains selected, sanitized
command output. No production fabric or cloud resource was changed.

## Versions and compatibility

| Component | Running version |
| --- | --- |
| hhfab / Fabricator | v0.51.5 |
| Fabric controller and switch agent | v0.144.1 |
| Leaf NOS | SONiC-OS-4.5.2-Enterprise_Base, virtual `vs` ASIC |
| Leaf FRR | 8.2.2 |
| External VM FRR | 10.3_git, container `quay.io/frrouting/frr:10.3.0` |
| Test server host-bgp / FRR | v0.4.1 / 10.5.1_git |

The installed `ExternalAttachment.spec.switch.ip` schema explicitly says to
leave both that field and `neighbor.ip` empty for BGP unnumbered over IPv6
link-local. This VLAB's Fabric v0.144.1 is the same Fabric version last
observed on the production frontend, so there is no version-based Fabric
schema difference to identify. Its installed CRD was tested here; the live
production CRD, NOS, and Edgecore software were not inspected. Standalone
Fabric v0.146.2 is newer than the Fabric pinned by hhfab v0.51.5 and was not
used in this test. Broadcom virtual SONiC behavior is not a hardware
validation of a physical Edgecore router.

## Isolation and before-state

The generated topology had `leaf-01/E1/1` (`Ethernet0`) cabled only to
`virt-external/enp2s1`; `leaf-01/E1/2` connected only to test `server-01`.
E1/3 and E1/4 were the existing spine links. Before the test there were no
VPCs, VPC attachments, or ExternalPeerings. The sole generated External,
Connection, and numbered ExternalAttachment were a disposable cabling
scaffold: its BGP neighbor was in `Connect`, and `enp2s1` had received zero
packets at the sampled instant. Those three scaffold API objects were deleted
before applying the test YAML. No existing Internet External or tenant VPC
was touched.

## Apply and originate routes

The objects were applied with `kubectl apply -f test.yaml` followed by
`kubectl apply -f return-route.yaml`. The first attempt at the latter had
`nativeVLAN: true`; admission correctly rejected that field for a HostBGP
subnet. The field was removed and the final file applied successfully.

The external VM already had a Linux VRF named `ext-bgp-01` from the
disposable generator scaffold. The following commands are the manual peer
side setup actually run, with the obsolete generated FRR BGP process and
default route removed before the test:

```sh
docker exec frr vtysh -c 'configure terminal' \
  -c 'no router bgp 64102 vrf ext-bgp-01' \
  -c 'vrf ext-bgp-01' \
  -c 'no ip route 0.0.0.0/0 172.31.1.2 enp2s0 nexthop-vrf default'
sudo ip link del enp2s1.10
sudo ip link set enp2s1 master ext-bgp-01
sudo ip link add test198 type dummy
sudo ip link set test198 master ext-bgp-01
sudo ip address add 198.51.100.1/24 dev test198
sudo ip link set test198 up
sudo install -o 100 -g 100 -m 0644 external-peer.conf /etc/frr/frr.conf
sudo systemctl restart frr.service
```

`test198` supplies a real connected `198.51.100.0/24` route. The FRR
`network` statement in `external-peer.conf` advertises it while that route
exists, with community `64513:100`. Removing the address withdrew it. The
test peer's route map accepted only `203.0.113.10/32` with community
`64512:200` from the fabric. The test External accepted only
`198.51.100.0/24` with community `64513:100`. Neither peer nor External
advertised a default route.

The return /32 was originated by the dedicated `server-01` VM, using the
preloaded Hedgehog host-bgp image and the HostBGP VPC subnet in
`return-route.yaml`:

```sh
docker run --network=host --privileged --name hostbgp --detach \
  ghcr.io/githedgehog/host-bgp:v0.4.1 \
  64514 vip-lab:v=0:i=enp2s1:a=203.0.113.10/32
```

That container put `203.0.113.10/32` on the server loopback and ran a BGP
`network 203.0.113.10/32` statement. `ExternalPeering` permitted that subnet
to the External, but did not originate the route itself. The test used ASNs
4200006632 on the leaf, 64513 on the external peer, and 64514 on the test
server. `External.spec.localASN` was omitted, so no local-AS override was
used. BFD was omitted and was not needed for the established sessions.

## Configuration layers

The `sonic-cli` output in `verification.txt` is Broadcom SONiC management CLI
syntax; it is not a command transcript for the manual Edgecore router. Leaf
FRR output is from `docker exec bgp vtysh`; its running config suppresses
some implicit interface-neighbor defaults. `sonic-db-cli CONFIG_DB` output
shows the structured intent, including `ipv6_use_link_local_only=enable` and
`capability_ext_nexthop=true`. The external peer file is FRR 10.3 syntax,
paired with Linux `ip` commands above. An Edgecore running a different NOS
needs those concepts translated to its own CLI.

## Withdrawal and cleanup

Withdrawal was tested by `sudo ip address delete 198.51.100.1/24 dev test198`
on the external VM. The connected route vanished; FRR retained an invalid
local network entry because network import checking was enabled, while the
leaf and server removed the prefix from BGP and their FIBs. The BGP session
remained Established.

Exact cleanup order for these test-created objects:

```sh
kubectl delete externalpeering.vpc.githedgehog.com vip-lab--ext-test
kubectl delete vpcattachment.vpc.githedgehog.com server-01--vip-lab
kubectl delete vpc.vpc.githedgehog.com vip-lab
kubectl delete externalattachment.vpc.githedgehog.com leaf-01--ext-test
kubectl delete external.vpc.githedgehog.com ext-test
kubectl delete connection.wiring.githedgehog.com leaf-01--ext-test
kubectl delete ipv4namespace.vpc.githedgehog.com bgp-lab
# On server-01:
docker stop hostbgp
docker rm hostbgp
sudo ip address delete 203.0.113.10/32 dev lo
# On virt-external:
sudo ip link delete test198
```

The entire local VLAB was then stopped and its test directory removed. The
generator's original numbered scaffold was not restored because the VLAB was
disposed. The shared hhfab download cache was left in place.

## Limits

This validates a virtual SONiC leaf and a Linux/FRR peer, not the target
Edgecore hardware/NOS. No BFD, leaf `localASN` override, multi-leaf failover,
reboot persistence, or production routing policy was tested. The return route
uses a dedicated HostBGP VPC and test server; no shared tenant VPC was used.

References: [Hedgehog External Peering](https://docs.hedgehog.cloud/latest/user-guide/external/),
[Hedgehog HostBGP settings](https://docs.hedgehog.cloud/latest/user-guide/host-settings/#hostbgp-container),
[hhfab v0.51.5](https://github.com/githedgehog/fabricator/releases/tag/v0.51.5),
[Fabric v0.146.2](https://github.com/githedgehog/fabric/releases/tag/v0.146.2).
