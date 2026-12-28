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

## Promotion (`deploy --promote`, `modules/promotion.nix`, `cli/fleetkit_cli/promote.py`)

`fleetkit stage` only tries. `fleetkit deploy shop --promote` stages every guest
whose system changes, and then gives production the same system, in place: a
proven switch ([pulumi.md](pulumi.md)) in the guest that is there, with its
data, address and identity. Who lets it in is a setting:

```nix
fleet.estates.shop.promotion = {
  default = "automatic";                # for the estate
  classes.data = "approval";            # per class of guest
  guests.till = {
    holds = [ "data" ];                 # what it holds
    mode = "automatic";                 # for this guest
  };
  guests.menu.holds = [ ];              # nothing: it can be made anew
};
```

The most specific one wins: the guest's `mode`, then its classes, then the
estate's `default`. A guest of several classes needs approval when one of them
does. `automatic` may be declared for anything. When nothing is declared:

| The guest | |
|---|---|
| `holds = [ ]` | automatic |
| holds `data`, `network`, `sign-in` or `hub` | approval |
| does not say what it holds | as one that holds `data` |
| is automatic, but does not say how it is staged (`staging.guests`) | approval |
| a node of a site | approval |

A class of your own (`classes.kiosk = "approval"`) can be named in `holds` too.

What happens:

1. What changes is staged, before anything else of the deployment, Pulumi's
   part included. One guest that fails its staging stops all of them. A guest
   declared with the method `none` is not staged. One that does not exist yet
   and is staged from itself (`copy`, `clone`, `standing`, `replica`) waits:
   Pulumi creates it, and the next deployment stages it.
2. A guest on `approval` waits. The deployment ends as not succeeded, its status
   is `waiting`, and the other guests do go on. It says what to approve:
   `--approve till=<hash of the system>` lets in that system, without staging it
   again on the same runner. If another one was built since, that one waits.
3. A guest that holds data, or does not say, gets a snapshot
   (`fleetkit_<time>`) before the first switch. One that cannot be taken stops
   the deployment. Where the storage has none, the guest waits for a person
   even when it is automatic, and the approval says `+no-snapshot`.
4. The switch is proven: on trial, checked, kept or taken back by the node. A
   rollback is software only; the message names the snapshot with the data from
   before, and going back to it is a person's decision, since it also loses
   what was written after. After a healthy switch the snapshots of earlier
   healthy ones are removed and the last one stays. The snapshot of a promotion
   that failed is never removed by fleetkit.

It is off by default: `--promote`, `"promote": true` in a request, or
`services.fleetkit.promote` (`FLEETKIT_PROMOTE`) for every switch the server
runs, which no request can undo. A scoped token needs `allow` to approve. With
`FLEETKIT_TRIGGER=verified` a run with a waiting guest stops for a person. The
return to the stable commit after a failed review is a promotion like any
other: a guest that waits is alerted, and the revert is opened all the same.

## Limits

- A copy or a clone holds the data as after a power cut; the service must be able
  to start from that, and what it had only in memory is not there. A service that
  writes its state out rarely (a blockchain node with a large cache) starts from
  its last write, which can be far behind: make it write before staging, and have
  a check that says how much came along.
- A probe of the original (ping, port 22) is no firewall. Keep the target's
  network apart on the server or router.
- A staged guest is not staged again by a change in how it is declared
  (`prepare`, another method). Destroy a kept one to have it made anew.
- What Pulumi changes is not staged. It has its own preview and guard, and goes
  on when a guest waits.
- The snapshot of the last promotion stays and grows with what is written; a
  thin pool must have room for it.
- One guest after the other, and from one runner: two runs exclude each other
  only when they share a state directory.
- A clone locks its original for the time it takes (under a minute on the lab);
  a backup of it in that time fails, and the other way round.
- Staged and production are not compared with each other beyond the checks.

Tested by `tests/staging.sh` (each method on a made-up estate, and each
refusal), `cli/tests/test_staging.py`, and `tests/lab_e2e.sh stage` on a real
Proxmox (each method on LVM-thin; `replica` between two connections to one
server, since that lab has one) and `tests/lab_e2e.sh promote` (one guest with
data, waiting, automatic and approved). ZFS was not tried, and neither was the
snapshot of a VM.
