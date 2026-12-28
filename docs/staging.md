# Staging (`fleetkit stage`, `modules/staging.nix`, `cli/fleetkit_cli/staging.py`)

A new system of a guest runs first in a guest that is not production, and must
pass there the trial and the checks of a proven deployment
([pulumi.md](pulumi.md), "Proven deployments"). It is off until an estate
declares it, per guest:

```nix
fleet.estates.shop.staging = {
  targets.bench = {
    on = "north/anvil";            # any declared node, of any site
    network = "north/trial";       # one that cannot reach production
    bridge = "north/br9";
    datastore = "north/fast";
    cores = 2;                     # limits, so that production is not starved
    memoryMiB = 4096;
  };
  guests.till = {
    method = "clone";
    target = "bench";
    vmid = 912;                    # the staged guest's own, unused
    address = "10.3.9.12";
    soak = 3600;                   # keep passing for an hour
    prepare = "rm -rf /var/lib/mailer/queue";
  };
};
```

```sh
fleetkit stage shop                # every guest that declares a method
fleetkit stage shop --on till
```

It fails unless every guest passed. Production keeps what it runs.

## Methods

| Method | The staged guest | Afterwards | Needs |
|---|---|---|---|
| `none` (default) | there is none | | |
| `throwaway` | empty, created from the guest's own declaration | destroyed | create |
| `copy` | a full copy of the running guest, disks and data, on any declared node | destroyed | a snapshot to copy from |
| `clone` | a thin clone of a snapshot of the running guest: quick, whatever its size | destroyed | thin clones, the same server |
| `standing` | such a clone | keeps running beside production; each new version is activated in it, in place | the same |
| `replica` | such a copy | keeps running on another server, likewise | a snapshot, another server |

What a provider offers is in the model (`offers` in `modules/staging.nix`), and
a method it cannot run is refused by the evaluation, with the reason: `clone is
not offered here: /data is on tank (zfspool), which has no thin clone of a
running container (lvmthin has)`. Another hypervisor or cloud is an entry there
and a class like `Proxmox` in `staging.py`.

| Proxmox | `throwaway` | `copy`, `replica` | `clone`, `standing` |
|---|---|---|---|
| container, disks on LVM-thin | yes | yes | yes |
| container, a disk on ZFS | yes | yes | no: ZFS clones only templates |
| container, a disk on another storage | yes | no | no |
| container with a mount that is not `backup = true` | yes | no: the copy would lack it | yes |
| VM | no | no | no |

A VM has its address in its own system, so a second one would answer for the
first, and it can be reached only over that network.

## What happens

1. The new systems are built on the runner, before any guest is made.
2. The staged guest is made on its server, over SSH. The original is
   snapshotted for a moment and never stopped. Nothing of this enters Pulumi's
   state: the staged guest is known by its description (`fleetkit staging of
   <estate>/<guest>`), and a guest by that vmid without it is never touched.
3. Before its first start it gets its own address, no other network, and none of
   the original's devices or hooks. It starts with its network off. An original
   with a directory of its server mounted, or with raw `lxc.` lines, is refused:
   a copy would share them.
4. `prepare` runs in it, as root, with the network still off.
5. The network comes on. If the staged guest can then open a connection to its
   original, it is cut off and stopped, and the staging has failed: a copy has
   the keys and the identity of production. The same when no address of the
   original is known, neither declared nor on its server.
6. The system is copied into it through the server, activated on trial, and
   checked until it passes twice in a row, then for `soak` seconds more. A unit
   that fails counts even when it had failed before: on production it does not,
   but here nobody else would notice. `module` can turn off one that cannot
   work in a staged guest.
7. It is destroyed, or kept (`standing`, `replica`). A kept one that failed goes
   back to the version that worked.

The staged system is the one production would get, to the store path. With
`module`, a NixOS module for the staged guest only (test secrets, a setting that
names production's own address), it is not, and the outcome says `exact: false`.

A throwaway guest has new host keys, so it cannot decrypt production's secrets;
a service that needs some gets test values from `module`.

## Limits

- A copy or a clone holds the data as after a power cut; the service must be able to start from that.
- A probe of the original (ping, port 22) is no firewall. Keep the target's
  network apart on the server or router.
- A staged guest is not staged again by a change in how it is declared
  (`prepare`, another method). Destroy a kept one to have it made anew.
- One guest after the other, and from one runner: two runs exclude each other
  only when they share a state directory.
- A clone locks its original for the time it takes (under a minute on the lab);
  a backup of it in that time fails, and the other way round.
- Staged and production are not compared with each other beyond the checks.

Tested by `tests/staging.sh` (each method on a made-up estate, and each
refusal), `cli/tests/test_staging.py`, and `tests/lab_e2e.sh stage` on a real
Proxmox (each method on LVM-thin; `replica` between two connections to one
server, since that lab has one). ZFS was not tried.
