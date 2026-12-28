# Deploying with Pulumi and Colmena (experiment)

Branch-only experiment, not for `unstable`. Terraform and OpenTofu are gone
from the deploy path: Pulumi provisions what exists (guests, pools, the GitHub
organisation), Colmena configures what runs on it, and one runner drives both,
from a command line, an HTTP API, or a GitOps server. What is deployed is
declared and type-checked in Nix; nothing is declared in Python or YAML.

```
fleet model ─ lib.pulumi.fromModel ─┐
pulumi.nix  (hand-written stacks) ──┴▶ lib.pulumi.stacks ─▶ pulumi.<stack> ─┐ fleetkit
fleet model ─ lib.mkHive ─────────────────────────────────▶ hives.<estate> ─┘ (CLI / API / GitOps)
```

## Pulumi.nix (`lib.pulumi`, `lib/pulumi/`)

An estate repo declares its stacks as Nix modules, the way NixOS declares a
system:

```nix
# flake.nix
pulumi = fleetkit.lib.pulumi.stacks {
  fleet = config.fleet;                  # the checked model
  modules = [ ./pulumi.nix ];
};

# pulumi.nix
{ fleetkit, config, ... }: {
  imports = [
    (fleetkit.lib.pulumi.fromModel { estate = "homelab"; })                  # stack homelab-guests
    (fleetkit.lib.pulumi.fromModel { estate = "homelab"; github = true; })   # stack homelab-github
  ];
  # What the model does not describe, beside what it does:
  stacks.homelab-guests.resources.backup-pool = {
    type = "proxmox:index/virtualEnvironmentPool:VirtualEnvironmentPool";
    properties = { poolId = "backup"; comment = "PBS targets"; };
    options.provider = "\${provider-proxmox}";
  };
  # Override anything with the module system:
  stacks.homelab-guests.backend = { type = "local"; path = "homelab"; };
}
```

Per stack: `estate` (what `fleetkit deploy <estate>` runs), `packages`,
`resources.<key> = { type; name?; properties; options; adopt?; }`, `variables`,
`outputs`, `backend`. Read-only: `program` (the checked program), `file` (it as
`Pulumi.yaml` in the store, by `builtins.toFile`), `secrets` (the sops
files its invokes read), and `adoptIds` / `adoptUnresolved` (below).

**Secret roots.** A stack's sops files (`secrets`, and its backend's) are
looked up in the estate repo. An estate whose model includes a tenant (another
repo, a flake input) declares the tenant's source as one more place to look:

```nix
# flake.nix
pulumi = fleetkit.lib.pulumi.stacks {
  fleet = config.fleet;
  modules = [ ./pulumi.nix ];
  secretRoots = [ inputs.xgcs ];         # every stack; a flake input, a path or a string
};
```

The same list is the module option `secretRoots` (next to `stacks`), and
`stacks.<name>.secretRoots` adds roots for one stack; all of them add up. A
root is a directory: absolute (a flake input's store path), or relative to
the estate repo. It is data beside the program (`pulumi.<stack>.secretRoots`):
declaring one changes no program. The runner reads it with the stacks, from
the checkout it runs ("Where sops files are looked up", below).

**Types.** Every resource's `properties` are checked against the pinned Pulumi
schema of its `type` (`lib/pulumi/types.nix`). Types are built only for the
types a stack uses: a stack with a container, a VM and pools evaluates in about
0.6 s. Errors are module-system errors at the property's path:

```
error: The option `stacks.mini-guests.resources.extra-pool.properties.poolID' does not exist.
error: A definition for option `stacks.mini-guests.resources.extra-pool.properties.poolId' is not of type `...'
error: stacks.mini-guests.resources.extra-pool.properties: proxmox:index/...:VirtualEnvironmentPool requires poolId
error: stacks.mini-guests: references to no resource or variable: nope
```

Any property also takes a `"${...}"` reference string; references are checked
to name a resource or variable of the stack, not typed. Packages with no pinned
schema are not checked.

## Adoption ids (`adopt`, `adoptIds`, `adoptUnresolved`)

A declaration of something that already exists says so with its provider id,
as data beside the program:

```nix
stacks.homelab-guests.resources.backup-pool = {
  type = "proxmox:index/virtualEnvironmentPool:VirtualEnvironmentPool";
  properties.poolId = "backup";
  adopt = "backup";            # the id the provider imports it by
};
```

- `resources.<key>.adopt` (string or null, default null): the provider id of
  the existing resource this declaration describes. `fleetkit adopt` uses it
  once, to import the resource into the stack's state. It is never rendered
  into the program.
- `<stack>.adoptIds` (read-only): `{ <resource key> = "<id>"; }` for every
  resource whose `adopt` is set.
- `<stack>.adoptUnresolved` (read-only): `{ <resource key> = "<why, and what
  value is needed>"; }` for every resource whose id the model does not
  determine (`resources.<key>.adoptUnresolved`, set by `fromModel`, while its
  `adopt` is null). The command asks for those, or the estate sets
  `resources.<key>.adopt` and the entry is gone.

```sh
nix eval --json <repo>#pulumi.homelab-guests.adoptIds
nix eval --json <repo>#pulumi.homelab-github.adoptUnresolved
```

**No program carries `import`.** `options.import` is not an option:

```
error: stacks.mini-guests.resources.extra-pool.options.import is not supported: an import left in a program destroys the adopted resource on a later `up`. Set stacks.mini-guests.resources.extra-pool.adopt = "<id>" instead: ...
```

and the stack's evaluation checks the rendered program itself for an `import`
option or any adoption field, so no other path can put one there. The reason
is [issue 61]: a container adopted with `options.import` was destroyed by the
next `up` because the `import` was still in the program (Pulumi planned a
replace, and `protect` did not stop it). With the ids outside the program there
is nothing to remember to remove.

`fromModel { estate; github ? false; adopt ? true; }` computes the ids from the
model (they are data, so by default; `adopt = false` leaves every one unset).
An estate overrides one with the module system
(`stacks.<s>.resources.<k>.adopt = lib.mkForce "..."`).

| Resource | id | |
|---|---|---|
| container, VM (bpg/proxmox) | `<node>/<vmid>` | |
| pool | `<pool_id>` | |
| `github_repository` | `<name>` | |
| `github_branch_default` | `<repository>` | |
| `github_membership` | `<org>:<login>` | |
| `github_team` | `<slug>` | unresolved unless the name is in slug form (`[a-z0-9]+(-[a-z0-9]+)*`, not all digits): the provider takes a slug or the numeric id, the model has the name |
| `github_team_members` | `<team slug>` | as the team |
| `github_team_repository` | `<team slug>:<repository>` | as the team |
| `github_organization_settings` | the organisation's numeric id | always unresolved |
| `github_actions_organization_permissions` | `<org>` | |
| `github_repository_environment` | `<repository>:<environment>` (`:` in the environment as `??`) | |
| `github_organization_ruleset` | the ruleset's numeric id | always unresolved |
| `github_issue_label` | `<repository>:<label>` | |
| `github_actions_variable` | `<repository>:<NAME>` | |
| `github_repository_file` | `<repository>:<path>:<branch>` (`:` in the path as `??`; an unset branch is empty: the default branch) | |
| `github_actions_secret` | `<repository>:<NAME>` | the import cannot read the value: the next run writes the model's (an update) |
| `github_actions_organization_secret` | `<NAME>` | the same |

The GitHub formats are those of integrations/github 6.13.0, each cited at its
rule in `lib/pulumi/adopt.nix` (the provider's `docs/resources/<name>.md` and
its importer at tag `v6.13.0`). An id the model does not determine is never
guessed.

## Where the declaring and the type checking happen

1. the model's module types and assertions (`modules/`), at eval;
2. Pulumi.nix: each property against the pinned schema, at eval;
3. `tests/pulumi.sh` / `tests/pulumi_nix.sh` (gates, offline);
4. `pulumi preview`: Pulumi's own check against the running provider.

## State backends (`lib/pulumi/backend.nix`, `cli/fleetkit_cli/backends.py`)

`fromModel` sets each stack's `backend` from the model: the estate's `backend`
(the GitHub stack: `git.backend`). Pulumi.nix can override it per stack. The
runner decrypts what the backend needs with `sops --extract` and registers
every decrypted value for redaction: an event or log line that contains one
shows `[secret]` (Pulumi does print a backend URL it cannot open).

| `fleet.backends` | Pulumi | Tested |
|---|---|---|
| `pg` (`connRef`) | `postgres://` from the decrypted connection string; one `pulumi_state` table, keyed by project and stack, so estates share a database (a `search_path` parameter moves it to a schema). A project in `localStacks` keeps local state. | yes, PostgreSQL 18 |
| `s3`, garage (`host`, `credsRef`, `bucket`) | `s3://<bucket>/<estate>/?endpoint=http://<garage lan address>:3900&region=garage&use_path_style=true`; keys from `credsRef` (`access_key_id`, `secret_access_key`) | yes, garage |
| `s3`, linode (`buckets.<estate>`, `credentials`) | `s3://<bucket>/<keyPrefix>?endpoint=...&region=...&use_path_style=true` | URL form only |
| `local` (`path`) | `file://<state dir>/<path>` (default `pulumi-state`) | yes |
| none | `PULUMI_BACKEND_URL` from the environment, or the deploy fails: never Pulumi Cloud by default | |

Path-style addressing is required for an IP or LAN endpoint (without it Pulumi
asks `<bucket>.<ip>`). The model gained `type = "local"` (with `path`) and a
garage `bucket`; `schemaPrefix` (a tofu notion) is not used.

## The runner (`packages.fleetkit`, `cli/`)

One pipeline for the CLI, the API and GitOps:

1. **render**: `nix eval` of `<repo>#pulumi` (estate, backend, file, secrets
   of each stack). Each stack of the estate gets a project dir, in a
   directory that belongs to this run alone ("A directory per run", below):
   ```
   <state>/runs/<time>-<pid>-<random>/<stack>/
     program      ->  /nix/store/<hash>-Pulumi.yaml   (a GC root; what the estate declares)
     needs-<i>    ->  each store path the program names (`realise`: a playbook), built here
     Pulumi.yaml       the program the engine runs: a copy, the unnamed guests protected
     secrets/...  ->  the sops files its invokes read
     Pulumi.<stack>.yaml   Pulumi's settings (the passphrase salt), copied in
     update-plan.json      the plan the up is bound to
   ```
2. **backends**: every stack's backend resolved and its secrets decrypted.
   Steps 1 and 2 finish for every stack before anything runs: a model that does
   not evaluate, or a secret that does not decrypt, changes nothing.
3. **infra**: per stack, the Pulumi Automation API (`install`, then
   `preview --save-plan`), engine events to the event stream, `show_secrets`
   off. The preview's step events become the stack's **plan**: one entry per
   resource that is not `same`. Every stack is previewed, and every plan
   passes the guard (below), before any stack is applied; then
   `up --plan`, stack by stack: the engine is bound to the plan the guard
   read. There is no `up` without one. Before the engine runs, the stack's
   state is read: a **pending operation** in it refuses the preview and the
   deploy ("Pending operations", below).
4. **nixos**: `colmena apply <goal>` (`build` for a preview) on
   `hives.<hive>` (default: the estate), after infra.

Every deploy's result names each program's store path and sha256
(`programs`, `program_sha256`): what ran, exactly; and `applied`, the stacks
whose `up` finished. A stack with playbooks of the Ansible add-on also has
`ansible.<stack>`: per playbook, whether it ran and whether its recap says it
changed anything, and an `ansible` event each (`docs/addons.md`).

```sh
fleetkit estates
fleetkit preview homelab                 # pulumi preview + colmena build; changes nothing
fleetkit deploy homelab --goal test      # pulumi up + colmena apply test
fleetkit deploy homelab --no-nixos --stack homelab-guests
fleetkit deploy homelab --allow-update web --allow-replace homelab-guests/old-ct   # the guard, below
fleetkit adopt homelab                   # what exists already: "Adopting what already exists"
fleetkit serve                           # the API (below); --repo for GitOps
```

### The guard: what an `up` may do to a guest (`cli/fleetkit_cli/guard.py`)

A summary line with counts (`replace: 1`) does not say what is replaced, and
the estate's own `protect` did not stop the replacement that issue #61 lost a
live container to. So the pipeline every `up` goes through (CLI, API, GitOps,
the action) reads the plan before applying it, and three layers keep the `up`
to what was read: the refusals, the engine's update plan, and `protect`.

- **The plan.** `[{ key, urn, type, op, steps, diff, replaceReasons,
  protected? }]` for every resource whose op is not `same`. `key` is the
  resource's key in the program (for a resource the program no longer has:
  its name in state); `op` is what happens to the resource (`create`,
  `update`, `replace`, `delete`, `import`); `steps` are the engine's ops
  behind it (a replacement is `create-replacement`, `replace`,
  `delete-replaced`); `diff` the changed property paths; `replaceReasons` the
  paths that force the replacement; `protected` is set when the engine itself
  refuses the step because of `protect`. It is in the `plan` event (as data
  and as text), in the `summary` event (`resources`: op → key and type,
  beside the counts), in the job's result (`plan.<stack>`), in the CLI's
  output and in the PR comment.
- **Guests** are every container and VM type of the provider
  (`cli/fleetkit_cli/guests.py`): `virtualEnvironmentContainer` (the
  container family), and `virtualEnvironmentVm`, `virtualEnvironmentVm2`,
  `vm`, `clonedVm`, `virtualEnvironmentClonedVm` (the VM family; all
  `proxmox:index/...`). **HA resources** (`haresource`,
  `virtualEnvironmentHaresource`) are gated like guests, and their `create`
  as well, under `--allow-create`: an HA resource tells the HA manager which
  state the guest it names must be in, so creating, changing or deleting one
  can start, stop or move a guest. `harule` and `hagroup` are not gated.
- **Every proxmox type is decided.** `guests.py` lists every resource token
  of the pinned name map (`providers/pulumi/names/bpg-proxmox-*.json`) in
  exactly one of four sets: guests, HA resources, not-a-guest with a reason
  (the four LVM storage types, which match the guest pattern on the `vm` in
  `Lvm`), and the rest, known and not gated. `tests/guest_types.py` (a gate)
  and `cli/tests/test_guests.py` fail when the provider has a token that is in
  none of them, when a listed token is not in the provider, and when a token
  whose name matches `vm`, `container` or `lxc` is anywhere but in the guests
  or the not-a-guest list. So a provider bump that adds a type, guest-like by
  name or not, fails the gate until someone decides what it is. And at run
  time the guard **refuses a resource whose type is of a `proxmox*` package
  and in none of the sets** (in the program, or in state and about to be
  deleted), whatever the request names: a program built against another
  provider version cannot slip a type past the lists.
- **Refused**, with nothing applied in any stack of the job, when the plan
  holds for a guest:

  | engine op | named with | API field |
  |---|---|---|
  | `replace`, `create-replacement`, `delete-replaced` (any step of a replacement) | `--allow-replace NAME` | `allow_replace: [NAME]` |
  | `delete` | `--allow-delete NAME` | `allow_delete: [NAME]` |
  | `update` (an in-place update reboots a container) | `--allow-update NAME` | `allow_update: [NAME]` |
  | `create` of a guest the stack declares as already existing, and of an HA resource | `--allow-create NAME` | `allow_create: [NAME]` |

  The flags repeat; a name allows that op for that resource only. The error
  lists each offending resource, its op and the flag it needs. A guest's
  `create` is gated only in the case below, and nothing is gated for other
  resources (pools, DNS, repositories): they are listed, always.
- **A guest declared as already existing is not created.** Seen live: 24 of
  27 guests were adopted, the nodes of the other three were powered off, and
  the stack's preview then planned `create` for those three. They exist; a
  deploy would have created over live vmids, and a create was not gated. Now
  the `create` of a guest that is not in state and for which the stack carries
  an adoption id (`adoptIds`, the same data `fleetkit adopt` imports by:
  `resources.<key>.adopt`, computed by `lib/pulumi/adopt.nix` for the model's
  guests) is refused with nothing applied: `create of guest db (...): declared
  as already existing (pve1/102): adopt it (fleetkit adopt), or pass
  --allow-create db`. The API field is `allow_create`, empty by default, so a
  deploy started by a merge or a push never creates such a guest; the action
  has an `allow-create` input. A guest without an adoption id creates as
  before. **Consequence:** a stack from `fromModel` computes an adoption id
  for every container and VM it renders (`<node>/<vmid>`), so there every
  guest that is not in state yet, a genuinely new one too, needs
  `--allow-create` once; the runner cannot tell a new guest from one that
  exists and was not adopted. A stack built with `adopt = false`, or a
  hand-written resource without `adopt`, is not gated. A resource listed in
  `adoptUnresolved` (declared, id not computable) is not gated either. A
  create-replacement is of a resource that is in state: it is a replace
  (`--allow-replace`).
- **A guest that two state entries hold is never deleted.** When the plan
  deletes a guest whose state id (compared by family and vmid) is also the id
  of another state entry, in this stack or in any other stack of the run, the
  delete is refused whatever is named, and the refusal prints no
  `--allow-delete`: the two entries are one real guest (an adoption under a
  second key, a guest moved between stacks without `pulumi state move`), and
  deleting either destroys the guest the other still manages. It says which
  entry, and how to drop the stray one from state (`pulumi state unprotect`,
  `pulumi state delete`: neither touches anything real).
- **Names are scoped to a stack.** `NAME` is `<stack>/<key>`, a URN, or a bare
  `<key>`. A bare key that is a resource of more than one stack of the request
  (in the program, or still in the state of a stack whose program dropped it)
  is refused as ambiguous, before anything runs, with the two spellings to
  choose from; `<stack>/` must be a stack of the request. A request for one
  stack (`--stack`) takes bare keys as before. When a key exists in two
  stacks, the refusal's flag is already written with the stack
  (`needs --allow-replace homelab-guests/web`).
- **A program with `import` is refused** whatever the flags
  (`options.import` on any resource): after an adoption a leftover `import`
  makes the next `up` replace the resource. Rendered programs never carry one;
  `fleetkit adopt` is how a resource is imported.
- **The `up` is bound to the plan (update plans).** The preview saves the
  engine's own plan (`pulumi preview --save-plan`), the `up` runs on it
  (`pulumi up --plan`), and Pulumi refuses, resource by resource, a step the
  plan does not have: `resource <urn> violates plan: properties changed`,
  `protect changed`, `delete is not allowed by the plan`. So a program or a
  state that changed between the preview and the `up` cannot do more than was
  read. The runner checks first (the sha256 of the program file and of the
  plan file, recorded in memory at plan time, must still match, and the
  targets and `--refresh` must be those of the preview); the engine is the
  check that does not depend on the runner. A violation is a failed job that
  says what had been applied by then. What was seen with Pulumi 3.247 and a
  file backend, offline (`random`, `tls`):

  | | |
  |---|---|
  | a changed program | refused per resource; resources the plan does allow are applied before the one that is refused fails the run (it is a per-resource constraint, not all-or-nothing) |
  | `--target` | the plan and the `up` must have the same targets. A plan made with a target and an `up` without one applies the planned resource and refuses every other change; an `up` with other or fewer targets is refused too. The runner passes the same list to both and refuses a mismatch itself |
  | `--refresh` | works with it on both, on either, or on neither (no drift could be made offline; drift that the `up`'s refresh finds and the plan did not have should be a violation, which is the wanted outcome, but that is not tested) |
  | imports (`fleetkit adopt`) | a plan saved from a preview with `import` and `--target` constrains the `up` that imports; clean imports apply. An untargeted resource *with* `import` is imported whatever the targets; one without is left alone |
  | secrets | values are encrypted in the plan file (`ciphertext`), which is 0600 in a 0700 run directory and deleted after its one `up`. A secret that changed after the plan is a violation. The violation message prints the changed property values, secret outputs in **plain text** (seen with a `RandomPassword` result): the runner strips those values from events, logs and errors (`[values withheld]`) |
  | `protect` | part of the plan: an `up` whose program changed a resource's `protect` is refused (`protect changed`) |
  | a preview that fails | writes no plan; no `up` can follow |

  No combination needed a fallback, and there is none: an `up` without a plan
  is refused in `infra.engine`.
- **Unnamed guests are protected, in the state and in the program.** What
  the engine does with `protect` (seen with Pulumi 3.247, `random`): it
  refuses to **delete** a resource the *state* protects, and to **replace**
  one that the state *and* the program protect. `protect` in the program
  alone does not stop a replace of a resource the state does not protect yet
  (the first deploy after the guests were made by an older runner, or after
  anything left one unprotected): this section used to say it did. So both
  are set:
  - before the first plan of a **deploy**, every guest in state that is not
    named for a replace or a delete is protected in state (`pulumi state
    protect`, one call per URN: a change of the state only), and so is one
    the estate itself protects even when it is named. If that fails, the
    deploy fails with nothing applied. A **preview** writes nothing;
  - the program the engine runs is a copy of the estate's (never the estate's
    file, never the store) in which the same guests have
    `options.protect = true`.

  Consequences, all seen with a real engine:
  - a change of `protect` alone is a `same` step: no update, no reboot;
  - a preview whose plan replaces or deletes a protected guest *fails in the
    engine*, with every step still in its events. The runner reads those and
    reports the usual refusal by name (`protected: true` on the entry); only a
    protection it cannot explain (a resource the estate protects itself, or
    one that is no guest) is passed on as the engine's error;
  - a guest named with `--allow-replace` is not protected in the copy, and the
    engine replaces it although the state still says protected. The `up`
    then records the copy's flag: the new guest is unprotected in state until
    the end of the run (next point);
  - a guest named with `--allow-delete` that the program no longer has is
    protected in state only, where no program can clear it. Once every
    stack's plan has passed, the runner runs `pulumi state unprotect` on
    exactly those URNs, previews again (the plan must be the one that was
    checked) and applies;
  - **after the `up`, whatever became of it** (it succeeded, failed, was
    cancelled, was refused at the second plan), every guest that is still in
    state and not protected is protected again: one that was unprotected for
    a delete that did not happen, one that was replaced. This used to be left
    as it was ("they stay unprotected in state"), also for a guest the estate
    itself protected. It is best effort: if a guest cannot be protected (the
    state cannot be read, the backend is gone), the run says so in capitals in
    its error, in an `error` event and in the result (`unprotected.<stack>`),
    with the command to run by hand. An entry that waits to be deleted (the
    old half of an interrupted replacement) is left alone;
  - a `protect` the estate sets is never removed: clear it in the estate.
- **During the `up`** each step is still checked before it runs. If a gated
  step comes up that the request did not name (it would have had to pass both
  layers above), the engine is stopped the hard way ("Stopping a run": two
  signals, then a kill). The step that tripped had started: the job fails and
  says it does not know whether it happened.
- A **preview** (`fleetkit preview`, `preview: true`) prints the same plan and
  marks what a deploy would refuse (`refused.<stack>` in the result); naming
  the resources in the preview request removes the mark.
- A refused deploy is a **failed job** whose `result` still carries `plan` and
  `refused`, so the PR comment (GitOps, or `actions/deploy`) shows the list
  and the commit status reads `deploy failed: refused: replace web`. A deploy
  started by a merge or a push names nothing, so it is refused; apply it by
  hand with the names: `POST /v1/deploys {"estate", "rev", "allow_replace":
  ["homelab-guests/web"]}`, or the action's `allow-replace` / `allow-delete` /
  `allow-update` / `allow-create` inputs on a `workflow_dispatch` run.

### A directory per run (`cli/fleetkit_cli/render.py`)

The project dir used to be `<state>/work/<stack>/`, one per stack, whose
`Pulumi.yaml` link every render repointed. A deploy previewed, and then
applied whatever the last render had left there: another job's commit, a
`fleetkit preview`, an adoption, `fleetkit render`. Now:

- every run (a deploy, a preview, an adoption, `fleetkit render`) renders into
  `<state>/runs/<time>-<pid>-<random>/`, which nothing else writes, and
  removes it when it ends (`fleetkit render` keeps its directory and prints
  it). The run holds a lock (`flock` on `.lock` in the directory) for as long
  as it lives; a directory that is a day old and whose lock can be taken is
  swept by the next run. (It used to be "whose pid is gone", which cannot
  tell two runs of one `fleetkit serve` process apart, nor see a run on
  another host that shares the state directory. Directories from before the
  lock, without the file, are still judged by their pid.) The Colmena hive
  file is written there too;
- the store path and the sha256 of the estate's program, and the sha256 of the
  copy the engine runs, are recorded when the run renders; before each `up`
  both files are hashed again and the `up` is refused on a mismatch
  (`render.Project.verify`, and again in `infra.apply` for the program and
  the plan file);
- Pulumi's settings file of a stack (`Pulumi.<stack>.yaml`: the passphrase
  salt) is the one thing that outlives a run. It is kept in
  `<state>/stacks/<stack>/` (the first one made stays; a file found in the old
  `work/<stack>/` is taken over) and copied into each run's directory. With
  Pulumi 3.247 and a file backend: without it a run makes a new salt, the
  state's secrets still decrypt (the state carries its own salt and the
  passphrase is the same), and the next `up` re-encrypts the state with the
  new salt; with the kept file the salt stays the same from every directory.

### Stopping a run

`pulumi cancel` is never called. On a self-managed backend (seen with the
file backend; S3 and PostgreSQL are the same code in Pulumi) it only deletes
the stack's lock file and returns success while
the engine keeps running, now unlocked: an unplanned replace ran to completion
that way. The runner starts the `pulumi` process itself, in its own session
(`infra.OwnedPulumi`, given to the Automation API as its `pulumi_command`), and
stops it by signal:

| | the engine (Pulumi 3.247, seen) |
|---|---|
| first cancel (`POST /v1/deploys/{id}/cancel`, Ctrl-C, SIGTERM, SIGHUP): one SIGINT | finishes the step in flight (however long: 9 s for an RSA key in the run that was watched), starts no other, saves the state, releases its own lock, exits. The runner waits for that; it cuts it short by itself only if `FLEETKIT_STOP_GRACE` (seconds) is set |
| second cancel: a second SIGINT | prints `terminating`, but with a provider call in flight it does **not** exit (100 s and counting with the `tls` provider). So 10 s later the runner kills every process of the engine's **session**: the engine and its plugins. Pulumi starts each plugin in a process group of its own inside that session, so killing the engine's process group, as the runner did before, left the provider plugin alive and executing the call in flight (seen: `pulumi-resource-tls` went on making its key). The session is read from `/proc`; whatever is still alive after the kill is named in the result (`STILL RUNNING after the kill: pid ...`) |
| after a kill | the stack's lock file is still there, and the state has a pending operation for the step that was in flight. The runner removes neither and says so: check that no pulumi process runs, then `pulumi cancel` (which then does the one thing it does: remove the lock); and settle the pending operation (below) |

The lock is the engine's and is left to it. A cancelled job's `result` has
`stopped`: `{stack, verb, why, completed: [{op, key}], in_flight: [{op, key}],
signals, engine, partly_applied, text}`, from the step events, and its `error`
is the sentence: `homelab-guests: the up was cancelled. Stopped after create
web (1 step(s) completed). No step was in flight. The stack may be partly
applied: preview it. The engine was told to stop after the step in flight.`
A step that had started and not finished is listed as in flight, "whether
they happened is not known", followed by what to do about the pending
operation it may have left (next section). The same is said when the engine
refuses a step (a plan violation), when the tripwire stops it, and when an
`up` fails.

### Pending operations

A run that is killed, or loses its backend, in the middle of a step leaves
that step in the state's `pending_operations` (`creating <urn>`, `updating`,
`deleting`, ...). Pulumi only warns about it. Seen with 3.247: after a killed
`create`, the next `up` **creates the resource again**, and the entry stays
in the state afterwards; for a guest whose first create did reach Proxmox
that is a second guest, made by an unattended deploy that named nothing.

So `infra.plan` reads the state before every preview and every deploy (and
before the preview that verifies an adoption), and **refuses while it holds
a pending operation**: the error names each one (`creating vm
(urn:pulumi:...)`), and says what to check and do:

1. look at what is really there: does the resource exist (for a guest: a
   container or VM with its vmid on the node)?
2. if it exists, adopt it first (`fleetkit adopt <estate> --resource <key>
   --apply`, with `--id <key>=<node>/<vmid>` if the model cannot compute the
   id; adopt's own import runs with the pending operation in place, and its
   verification then asks for step 3);
3. remove the pending operation: `pulumi stack export --file state.json`,
   delete the entry from `deployment.pending_operations`, `pulumi stack
   import --file state.json`, with the stack's backend and passphrase.

The job's result has `pending.<stack>: [{type, urn, key}]`. Nothing clears a
pending operation automatically: whether the step happened is exactly what
the runner cannot know.

On the command line SIGINT, SIGTERM and SIGHUP are that cancel (`deploy`,
`preview`, `adopt`): the run ends through its cleanup instead of dying where
it stands, and prints what was done.

`PULUMI_CONFIG_PASSPHRASE(_FILE)` encrypts Pulumi's secrets in state. Each
stack's backend can declare where its own passphrase is, so one run can read
stacks with different passphrases (`adopt` reads every stack of the estate):
`fleet.backends.<b>.passphraseRef = "sops:<estate>/<file>#<key>"` (any backend
type). The runner decrypts it with sops (`backends.env_for`, the same path and
secret roots as `connRef`) into a 0600 file in a 0700 temporary directory
(under `$XDG_RUNTIME_DIR` when set), passes only the path as
`PULUMI_CONFIG_PASSPHRASE_FILE`, registers the value for redaction, and
removes the directory when the process ends. The declared passphrase wins
and the environment's is then not passed on to Pulumi. The environment's is
the fallback for stacks whose backend declares none, and for a declared one
this machine cannot decrypt (an `infra passphrase` event says so): an
operator whose age key does not open the deploy server's copy sets
`PULUMI_CONFIG_PASSPHRASE_FILE` to that stack's passphrase, and every other
stack still gets its own. With neither, the
run is refused. `SOPS_AGE_KEY_FILE` decrypts the model's. `pulumi-bin`, `colmena`, `sops` and
`git` come with the package; `nix` is the host's.

### Where sops files are looked up (`render.secret_roots`)

A stack's sops files (those its invokes read, and its backend's `urlSecret` /
`env` / `passphraseSecret`) are relative paths. Each is looked up, in this order, under:

1. the estate repo: the working tree, or in GitOps mode the checkout of the
   job's commit;
2. the stack's `secretRoots`, as the estate's flake declares them ("Secret
   roots", above). They come from the same `nix eval` of `<repo>#pulumi` as
   the stack, so each job reads the roots of its own commit: a tenant's source
   is a store path that changes with the estate repo's `flake.lock`, and
   nothing is kept from one job to the next. Evaluating a flake input fetches
   it, so its source is on disk by then;
3. `FLEETKIT_SECRET_ROOTS` (colon-separated directories), from the runner's
   environment: the same for every job, for what no flake declares.

A declared root that is not a directory on the runner's host fails the render,
before anything is planned, and the error names it:

```
secret root /nix/store/...-source (declared by the estate's flake: secretRoots) is not a directory on this host; ...
```

(a store path that is not a flake input's source, e.g. a derivation's output,
is not built by the runner). Before `secretRoots`, a tenant's source could
only be given as `FLEETKIT_SECRET_ROOTS=$(nix eval --raw .#tenants.xgcs)`: one
value for the whole process, so a server (`fleetkit serve --repo`), whose jobs
each run another commit, could not preview or deploy an estate with a tenant.

### HTTP API (`cli/fleetkit_cli/api.py`; OpenAPI at `/docs`)

| | |
|---|---|
| `POST /v1/deploys` | `{estate, stacks?, rev?, infra, nixos, hive?, on[], goal, preview, refresh, targets[], allow_replace[], allow_delete[], allow_update[], allow_create[]}` (names: `<stack>/<key>`, a URN, or an unambiguous key) → 202 and the job; 403 naming the field when a scoped token's scope refuses it ("Scoped tokens") |
| `GET /v1/deploys[/{id}]` | jobs / one job (state, result with rev, programs and their sha256, the plan, what was refused, `applied`, and `stopped` when an up did not finish; error) |
| `GET /v1/deploys/{id}/events?after=&wait=` | events from a sequence number, long-polling |
| `GET /v1/deploys/{id}/stream` | the same as server-sent events, ending with the job record |
| `POST /v1/deploys/{id}/cancel` | the engine is signalled ("Stopping a run"; a second call: the hard way), or colmena terminated. Never `pulumi cancel` |
| `GET /v1/estates` | estates and their stacks |
| `GET /v1/gitops`, `POST /v1/gitops/sync` | GitOps status; fetch and deploy what changed now |
| `POST /v1/hooks/github` | GitHub webhook, `push` and `pull_request`, HMAC-signed (no bearer) |

Bearer auth on every `/v1` route but the webhook; `--no-auth` only on
loopback. One deploy per estate at a time (409 with the running job's id).
Jobs are records plus JSONL event logs; a job cut off by a restart reads
`interrupted`. A job's record says who started it, `by`: the name of a scoped
token (below), `api-token` for the unscoped one, `gitops` for a job the server
started itself (a push, a poll, a pull request), `no-auth`; never a token.

#### Scoped tokens (`cli/fleetkit_cli/tokens.py`)

`FLEETKIT_API_TOKEN` (or `_FILE`, `--token-file`) is one token that can do
everything: any estate, any stack, an apply, any hive, every job. It stays
exactly that. A server that deploys several estates can also hand a caller the
right to deploy one of them: named tokens, each with a scope, in a JSON file
(`FLEETKIT_API_TOKENS_FILE`, `--tokens-file`). The case it is for: a tenant's
CI runner that may start a NixOS deploy of the tenant's hosts and has no right
over the operator's estate or over infrastructure.

```json
{"tokens": {
  "tenant-ci": {
    "file": "/run/secrets/fleetkit-token-tenant-ci",
    "estates": ["tenant"],
    "infra": "preview",
    "nixos": "apply",
    "goals": ["dry-activate", "switch"]
  },
  "tenant-reader": {
    "sha256": "<64 hex digits: sha256 of the value>",
    "estates": ["tenant"]
  }
}}
```

The file holds no value. Each token is named by `file`, the path of a file
that holds the value (read once at start, surrounding whitespace dropped; a
relative path is relative to the tokens file), or by `sha256`, the hex digest
of the value (`printf %s "$value" | sha256sum`). So the names and scopes can
be public configuration (the NixOS module renders them into the store) while
the values stay in secret files. A token is a bearer secret looked up by its
digest: make it long and random (`openssl rand -hex 32`), because the digest
of a guessable value can be searched by anyone who reads the file.

| Field | Meaning | Default |
|---|---|---|
| `estates` | estates the token may name in a request; it sees the jobs and stacks of these and of no other | none |
| `hives` | hives the token may deploy. A request's `hive` defaults to its estate, and the hive it would deploy must be in this list | the same names as `estates` |
| `infra` | the Pulumi stage: `none` (a request must send `infra: false`), `preview` (`infra` only together with `preview: true`) or `apply` | `none` |
| `nixos` | the Colmena stage: `none` (a request must send `nixos: false`), `build` (only together with `preview: true`) or `apply` | `none` |
| `goals` | Colmena goals an apply may use | `["dry-activate"]` |
| `revs` | `deploy-branch`: the commit a request names, **for a preview too**, must be on the deploy branch or on a preview branch (`FLEETKIT_PREVIEW_BRANCHES`), anywhere in their history; `head`: it must be the head of the deploy branch, or in a preview the head of a preview branch too; `any`: any commit the repo has | `deploy-branch` |
| `allow` | whether a request may carry `allow_replace`, `allow_delete`, `allow_update`, `allow_create`, `targets` or `refresh` | `false` |

A token with only `estates` can read its estates' jobs and start nothing:
a request that runs neither stage (`infra` and `nixos` both `false`) is
refused for every scoped token (`403` on `nixos`), because such a job would
still hold the estate's one deploy slot against the operator and a push, and
fetch and check out a commit.

What the server does with a scoped token:

- **`POST /v1/deploys` is checked before a job exists.** A request outside the
  scope is `403` with `{"detail": {"error": "token <name>: ...", "field":
  "<the field that was refused>"}}`, and nothing is created: no job, no record,
  no event. A field the scope does not allow must be absent or at its default;
  it is never dropped in silence and the rest run. That includes the defaults
  that ask for more than the scope gives: `infra` and `nixos` default to
  `true` and `goal` to `switch`, so a token with `infra: none` must send
  `"infra": false`, and one without `switch` in `goals` must name its goal.
  (A request that applies nothing with Colmena, a preview or `nixos: false`,
  may leave `goal` at its default.) `stacks` needs an `infra` other than
  `none`, `on` a `nixos` other than `none`; both stay inside the request's
  estate and hive. `preview` and `pr` (a label on the job) are free.
- **The check is default-deny.** It walks the fields of the request model
  (`DeployRequest`): a field `tokens.py` does not classify is refused for a
  scoped token unless it is at its default, so a field added to the API later
  is closed to scoped tokens until someone decides what it means for them
  (and `cli/tests/test_api.py` fails until it is classified).
- **`hives` is checked as well as `estates`**, because a request may name any
  hive while naming another estate: an estate check alone would let a tenant's
  token deploy the operator's hive.
- **`revs: deploy-branch` holds previews too.** A preview evaluates the commit
  with the server's credentials present, and the unscoped token may preview
  any commit ("The deploy branch is the gate", below). For a scoped token the
  server fetches, resolves the request's `rev` (none: the deploy branch head)
  and refuses it unless it is a commit on the deploy branch or on a preview
  branch; a rev that names no commit gets the same answer. The job's `rev` is
  then that commit's sha, so a branch that moves afterwards does not change
  what runs. A commit that is only on a preview branch passes this check and
  can be previewed; deploying it still fails in the job, as for anyone ("is
  not on stable"). A server without a repo has no revs: a scoped token there
  may not send one.
- **`revs: deploy-branch` lets the token choose among the branch's history;
  `revs: head` does not.** The hive, its node names (`on`) and the estate's
  stacks are read in the tree of the commit that runs, so a scope of
  `[estate t, hive t]` means whatever `pulumi.t` and `hives.t` were at that
  commit. With `deploy-branch`, a token whose goals include `switch` can
  switch its hosts back to any earlier commit of the deploy branch: a
  configuration from before a fix, or one in which `hives.t` had other hosts.
  That is a rollback, which some callers are meant to have. For one that is
  not (a CI runner that deploys what was just merged), say `revs: head`: the
  request's `rev` must then be absent or name the head of the deploy branch
  as the server has just fetched it, or, in a preview, the head of a preview
  branch. A runner that sends the sha it was started for is refused (`403` on
  `rev`) when the branch has moved on since, and deploys nothing stale.
- **Reads.** `GET /v1/deploys` lists the jobs of the token's estates only;
  `GET /v1/deploys/{id}`, `/events`, `/stream` and `POST .../cancel` on another
  estate's job are `404` with the same body as an id that never existed, so
  ids do not leak. `GET /v1/estates` names its estates only. It sees every job
  of its estates, whoever started it.
- **`GET /v1/gitops` and `POST /v1/gitops/sync` are `403`**: they are about
  every estate.
- **Comparison.** The bearer value is hashed and compared with every
  configured digest, each in constant time and with no early exit: the time
  taken says neither which token matched nor whether one did. Only digests
  are kept in memory. Neither a value nor a digest is put in a job, an event,
  a log line or an error.
- **The server does not start with fewer tokens than were configured.** A
  tokens file that cannot be read or is not the JSON above, an unknown key or
  value, a `file` that cannot be read or is empty, a `sha256` that is the
  digest of the empty value, a name used twice or one of the reserved `by`
  names, and two tokens with the same value (which scope a request had would
  depend on the order of the file; an unscoped value that differs from a
  scoped one only by whitespace around it counts as the same) are each an
  error at start that names the file and the token, not the value. `--no-auth`
  together with a tokens file is refused too.

What a scope does not do: it does not limit which stacks of its estate or
which nodes of its hive a request names, and it does not rate-limit. `revs:
deploy-branch` and `revs: head` both trust whoever can push to the deploy and
preview branches: a scoped Pulumi preview of an estate evaluates what they
pushed, with the server's credentials present. A token that may run a stage
can hold its own estate's deploy slot (one deploy per estate) for as long as
its jobs run; it cannot hold another estate's.

## Proven deployments (`--prove`, `FLEETKIT_PROVE`, `cli/fleetkit_cli/prove.py`)

`colmena apply switch` that exits 0 says that commands ran. A proven
deployment says that each node works, and puts back the ones that do not:

1. Colmena builds and copies the systems (`push`, then `keys` where a node has
   any). Nothing is activated; a build or a copy that fails, or a node that does
   not answer, changes nothing anywhere.
2. Each node activates the new system **on trial**, in a systemd unit of its
   own (`activate.sh`, sent over SSH; the node needs nothing installed first):
   `switch-to-configuration test`, which leaves the boot default alone.
3. The node runs its checks until they pass twice in a row: no unit fails, or
   keeps being restarted, that did not before, and every `fleetkit.deploy.checks` exits 0.
4. The runner connects again, on a new connection. That is the proof that the
   node can still be reached, and only then does the system become permanent.

When a step fails the **node itself** activates its previous system, also when
its network is gone, or the trial is killed. A restart in between boots
whatever was the boot default before (after an earlier `--goal boot` that is not
the system that ran).

```nix
fleetkit.deploy = {
  checks.api.script = "curl -sf http://127.0.0.1:8080/health";
  checkTimeout = 120;     # seconds the checks have to pass
  confirmTimeout = 120;   # seconds the runner has to come back
  rollback = true;        # false for a release that changes the format of its data
};
```

`rollback = false` makes the system permanent before it is activated and never
goes back: a failed check is only reported. A generation is software and
configuration; the data needs a snapshot.

A node ends `healthy`, `rolled-back`, `unhealthy` (it runs the new system and
does not pass) or `unknown` (no answer in time); the job's `result.nodes` has
each with `expected`, `previous`, `running` and `detail`. Anything but
`healthy` on every node fails the job. A job's record has a `status` beside its
`state`: queued, deploying, previewed, applied (it ran, nothing says that it works),
healthy, waiting (for an approval), unhealthy, failed, unknown, cancelled.

It is off by default: `deploy --prove`, `"prove": true` in a request, or
`services.fleetkit.prove` for every switch the server runs, which no request
can undo. The server itself is then not restarted by a deploy of its own host
(the job would end with it): restart it afterwards. It applies to the goal `switch` only. Limits: a new kernel or initrd
is not tried, since neither runs before a restart; Pulumi's changes are not
undone; and one node that goes back does not take the others with it.

Tested by `cli/tests/test_prove.py`, `tests/activate.nix` (a NixOS VM: each way
to fail) and `tests/lab_e2e.sh` (a container and a VM on a real Proxmox).

To try a system in a guest that is not production first, and to say which guests
get it without a person, see [staging.md](staging.md).

## Adopting what already exists (`fleetkit adopt`)

A resource that exists but is not in a stack's state (a container made by
hand, a repository, a pool) is brought in by a command, not by an option in
the program:

```sh
fleetkit adopt homelab                              # the report; changes nothing
fleetkit adopt homelab --stack homelab-guests --resource web --json
fleetkit adopt homelab --id old-ct=pve2/300         # an id the model cannot compute
fleetkit adopt homelab --apply                      # adopt what imports cleanly
fleetkit adopt homelab --apply --accept-update web  # ... and web, updated in place
fleetkit adopt homelab --apply --accept-absent new-ct   # new-ct really does not exist yet
fleetkit adopt homelab --resource deploy-token --apply   # a secret: only when named
```

**Adopting a guest without rebooting it.** An import does not record some
arguments of a guest (a container's `cpu`, `memory`, `vmId` and default
`console`), so its adoption carries an update for them, and a reboot, even
when every value matches. The recipe that avoids it:

```nix
# the estate, once (or per guest: fleet.guests.<estate>.<guest>.adoption.unrecorded)
fleet.estates.homelab.guestDefaults.adoption.unrecorded = "ignore";
```

```sh
nix eval --json .#fleet.report.unrecordedIgnored   # which guests, which arguments
fleetkit adopt homelab                             # the report: import, or import+local
fleetkit adopt homelab --apply                     # no --accept-update, no reboot
fleetkit preview homelab                           # all same
```

The switch puts those arguments under `ignoreChanges` in the **real** program
(the one every deploy runs; ignoring them only in the temporary adoption
program would leave the update for the next deploy). What is then left of a
container's adoption is `timeoutStart`, a provider-local setting: status
`import+local`, applied with the import. Any other difference is still
`import+update` or `import+unrecorded` and still needs the declaration fixed
or `--accept-update`. The cost is in `guest-model.md` ("Adoption without a
reboot"): the engine applies no change to those arguments on such a guest
until it is set back to `adoption.unrecorded = "apply"`, and that deploy
reboots it once. Seen on a real container (2026-10-08, [issue 61]): no task on
the node, no reboot, the next preview (also with `--refresh`) all `same`. For
a VM the list is from the provider source and was not run.

Each stack exposes `adoptIds` (`{ <resource key> = <provider import id>; }`)
and `adoptUnresolved` (`{ <resource key> = <why no id>; }`) beside its
`program`; `--id KEY=ID` adds or overrides an id. A kit that does not expose
them yet adopts only by `--id`.

1. The stacks are rendered into this run's own directory and each selected
   stack's state is read (the Automation API's export). **To adopt** =
   resources with an id that are not in state. A resource already in state is
   never touched (the report says so, also when `--id` names it). An
   unresolved resource without `--id` is listed as `cannot adopt: <why>` and
   skipped.
2. **An id that is already in state under another URN is refused**
   (`duplicate`), before any engine run. "In state" used to mean the URN the
   declaration computes to; a renamed resource key (or project, or stack)
   whose id is that of a guest already in state was imported a second time,
   the state then held two entries for one guest, and the next deploy planned
   a delete of the one the program no longer has: the live guest. Now the id
   is compared with the `id` and the `importID` of every state resource of the
   same type; a guest's `<node>/<vmid>` also matches a state id that is the
   vmid. The refusal says how to rename in state instead (`pulumi state
   rename '<urn>' <key>`), and makes the command exit 1 with or without
   `--apply`. Three more cases are the same refusal:
   - **the id is in the state of another stack of the estate**, selected or
     not (`twinStack` in the entry). Every stack of the estate is rendered and
     its state read before anything is adopted (only when there is something
     to adopt); a stack whose state cannot be read fails the command. The
     check used to look at the adopting stack alone, so a guest that moved
     from one stack's program to another's was imported into the second while
     the first still held it;
   - **two resources of the run resolve to one real resource** (two keys with
     one id, in one stack or in two): both are `duplicate` (`same` names the
     others), neither is imported;
   - **the type tokens of one family are one resource**: a VM is the same VM
     under `virtualEnvironmentVm`, `virtualEnvironmentVm2`, `vm`, `clonedVm`
     and `virtualEnvironmentClonedVm`, so a state entry of any of them with
     that vmid is a duplicate (a container token and a VM token are not: one
     vmid is one or the other).
3. A **temporary program** is written to a temporary directory (the system's,
   not the state dir): the stack's program with `options.import` set on the
   resources to adopt. The adopted guests are protected in it, as in any run;
   every other resource that is already in state carries exactly the
   `protect` its state entry has, no more and no less. (It used to carry the
   deploy's `protect` on every guest, and the adoption's `up`, which targets
   what the adopted resources depend on, wrote that into the state of
   resources it promised not to touch.)
4. It is previewed with `--target` on those resources and on what they depend
   on (their provider; anything a property refers to). **The report**, per
   resource, its `status`:

   | status | |
   |---|---|
   | `import` | the declaration equals the live resource |
   | `import+update` | it differs: importing it also updates it in place (a guest reboots) |
   | `import+unrecorded` | the only differences are properties the import did not record, so no live value is known and the engine plans an update for them anyway. For a container that update still **reboots** it, even if every value matches; the report and the refusal say so, and `--accept-update` is still required. Known cases for bpg containers and VMs: `cpu`, `memory`, `vmId`, `timeoutStart`, `scsiHardware`. `adoption.unrecorded = "ignore"` in the model takes them out of the difference (above) |
   | `import+local` | a container or VM whose **only** differences are provider-local settings, its `timeout*` properties: the provider keeps them in state and sends no change to the hypervisor (no task on the node, no reboot). Needs no `--accept-update`, the report says so (`note`), and it is applied with the import. One other property in the difference and it is `import+update` or `import+unrecorded` as before |
   | `import+secret` | a GitHub secret named with `--resource`: its value cannot be read back, so adopting it writes the declared value. Naming it is the acceptance |
   | `secret` | a secret that was not named: listed, not adopted (`--resource KEY`) |
   | `absent` | the engine says, in exactly its own words and nothing besides, that nothing exists by this id: `resource '<id>' does not exist` (`Preview failed: ` before it), with the `import failed` of the step. "Does not exist; a deploy will create it". Not in the import set. For a resource that is no guest: not an error, exit 0. **For a guest, `--apply` refuses** unless the key is named with `--accept-absent KEY`: a guest that does exist, on another node or under another vmid, would be created a second time by the next deploy. (This used to be any message containing `does not exist`, `not found` or `404`: bpg's `Configuration file 'nodes/pve2/lxc/105.conf' does not exist` for a container that lives on another node, a proxy's `404 page not found` and a missing provider binary were all reported as absent, ok.) |
   | `duplicate` | its id is in state under another URN (2. above) |
   | `other` | the plan would create, replace or delete it |
   | `error` | the import failed for any other reason, whatever its text mentions, with the provider's message |
   | `in-state`, `unresolved`, `no-id` | nothing to do; no id |

   A resource that cannot be imported ends the engine's run at that resource:
   the others were not compared (seen with a real engine: resources after it
   get no event at all). So the preview is **run again without** the absent
   and the failed ones, until what is left compares completely; and a
   resource whose import only started (no result event) is never reported as
   a clean `import`.

   Each difference is `{path, live, declared, liveKnown, declaredKnown,
   liveFrom, declaredFrom, kind}`. Both sides are there whenever the engine
   gives them, with `false`, `0` and empty values kept: `liveKnown: false`
   (and no `live` key) is "no value", which is not `live: false`. The live
   value comes from the inputs the import read (`liveFrom: inputs`) or, for
   what those leave out because it equals the zero value (a `false`, a `0`),
   from the state that was read (`state`); the declared one from the
   declaration, or from what the provider will set when it is not declared
   (`provider default`). `kind` is `real` (a live value is known and the
   engine says it differs) or `unrecorded`. Secrets are `[secret]`, like the
   event stream. What the engine sends: an `import` step, then an `update`
   step (or the steps of a replacement) with the live resource as `old`, the
   declaration as `new` and the differing top-level properties in `diffs`.
   Its `detailedDiff` (nested paths, add / delete / update kinds) is used when
   it is there (`engine` in the entry). The pinned Python SDK (3.192) gives
   `diffs` only: it reads the engine's `detailedDiff` under the wrong name
   (`detailed_diff`) and so always drops it, which `infra.py` corrects. Seen
   with a real engine: the kubernetes provider sends `detailedDiff` and then
   *no* `diffs` (without the correction such a change had no paths at all);
   `random` and `tls` send `diffs` and no `detailedDiff`. Which of the two the
   bridged Proxmox and GitHub providers send is not verified; both are read.

   `--json` prints the report as one JSON document on stdout (events go to
   stderr): `{estate, apply, applied, ok, refused[], stacks.<stack>.{program,
   resources[{key, type, urn, id, status, diff[...]}], other[], verify?}}`.
   It is what a person or an agent reads to make the declaration match what
   is there.

   **Provider-local** is a fixed list per resource type
   (`cli/fleetkit_cli/guests.py`, `LOCAL_PROPERTIES`), matched on the type and
   on the top-level property of every path in the difference; an update for
   which the engine names no property is never local. Container:
   `timeoutClone`, `timeoutCreate`, `timeoutDelete`, `timeoutStart`,
   `timeoutUpdate`. VM: `timeoutClone`, `timeoutCreate`, `timeoutMigrate`,
   `timeoutMoveDisk`, `timeoutReboot`, `timeoutShutdownVm`, `timeoutStartVm`,
   `timeoutStopVm`. No other guest type, no other resource. From the provider
   source at v0.115.0: neither `containerUpdate` (`container.go`) nor
   `vmUpdate` (`vm.go`) tests any of them with `HasChange`; both build the
   config request from the other arguments and skip it when it is empty
   (`containerUpdate`: "timeouts ... (provider-local) don't trigger an
   empty-body PUT"; `vmUpdate`: `if !updateBody.IsEmpty()`). The values bound
   the provider's own waiting (`context.WithTimeout`) and are the `timeout` of
   a start, shutdown or reboot it makes for another reason; `timeout_start`
   (container) and `timeout_move_disk` (VM) are deprecated and read nowhere.
   The update still reads the guest (its config, its status), which changes
   nothing. Seen for a container's `timeoutStart` only; the VM's are from
   source (`vmReadCustom` fills all eight in at import, so a VM has such a
   difference only when the model declares one, which the kit does not
   render). `tests/guest_types.py` (a gate) holds the list against the pinned
   provider: every `timeout*` property of the two types, nothing else.

   `--resource`, `--id`, `--accept-update` and `--accept-absent` take a
   resource key. A key that two of the selected stacks have is refused as
   ambiguous: run one stack (`--stack`).
5. Without `--apply` that is all: nothing changed.
6. With `--apply`, refusals, all before anything is applied in any stack:
   - a resource that would be `import+update` or `import+unrecorded` and is
     not named with `--accept-update KEY`. For a guest the update is a reboot,
     and the message says so. Fix the declaration, or accept the update. An
     `import+local` resource is not refused: there is nothing to accept;
   - a plan that holds anything but `import`, `update` and `same`: any create,
     replace or delete, of the resource or of something targeted with it (a
     dependency that is not in state yet). The one exception is the `create`
     of a provider or of the stack itself in a new stack: those exist only in
     state;
   - a `duplicate`, and an `error`;
   - an `absent` guest that is not named with `--accept-absent KEY`.

   Then the temporary program is applied with the same targets, **bound to
   the update plan of the preview the report was made from** (as every `up`
   is), the temporary directory is removed, and the **real** program (no
   `import`) is previewed. That check fails, and the command exits non-zero,
   when an adopted resource is not `same`, **or when the preview deletes or
   replaces any guest, or any resource whose state id is one that was just
   adopted**, under whatever URN (`verify.differs`, `verify.destroys`). It
   prints what; it does not try to fix it. **Every other stack of the estate
   that has state is previewed as well** (`stacks.<stack>.verify`, with
   `scope: "adopted ids"`): it must not delete or replace anything that holds
   an adopted id (compared as in 2., and as the plain id string under any
   type). A stack that cannot be previewed (a pending operation, a backend
   that does not answer) is not verified, and the command exits non-zero.
7. `import` is never written anywhere that lasts: only into the temporary
   program, whose directory is removed on every way out (a refusal, an error,
   an interrupt). SIGTERM and SIGHUP are an orderly exit too, like Ctrl-C
   ("Stopping a run"). After a hard kill it stays in the system's temporary
   directory, which no run reads; the next `fleetkit adopt` removes the
   `fleetkit-adopt-<pid>-*` directories of processes that are gone.

Why `import` never stays: with it still in the program after the adoption, the
next `up` planned `replace: 1` for the adopted container and ran
`delete-replaced` on it (issue #61). The runner's guard refuses such a program
for the same reason.

Adoption is a CLI command only: the API's jobs are deploys (one request type,
one runner), so there is no `POST /v1/adoptions`. Run it where the stack's
state is reachable: with a `local` backend, on the deploy server (as its
user, with its state dir); with `pg` or `s3`, from any operator's machine.
Pulumi's own stack lock keeps it apart from a running deploy, and it writes
nowhere a deploy reads.

## Forgetting a retired resource (`fleetkit forget`, `cli/fleetkit_cli/forget.py`)

A guest retired from the model and deleted in Proxmox stays in the stack's
state, protected (the runner protects every guest), and every later preview
fails with `cannot be deleted because it is protected`. `fleetkit forget`
drops that one entry from state (`pulumi state unprotect`, then
`pulumi state delete`); nothing real is touched.

```sh
fleetkit forget homelab homelab-guests '<urn>'           # the checks and the report only
fleetkit forget homelab homelab-guests '<urn>' --apply   # remove it
```

Refused, with nothing changed, unless: the URN is not in the rendered program
of the stack; it is in the stack's state; and, for a Proxmox container or VM,
its vmid (the state id) is not among the guests the cluster reports
(`/api2/json/cluster/resources?type=vm`, read with the endpoint and API token
of the provider resource in the stack's state). A provider or stack resource is
never forgotten. The engine's own refusal of a resource others depend on
stands (no `--force`). Like adoption it is a CLI command only (no API route:
the API's jobs are deploys); run it where the stack's state is reachable.

## Rehoming a guest moved by hand (`fleetkit rehome`, `cli/fleetkit_cli/rehome.py`)

A guest moved between nodes in Proxmox (`pct migrate`, a restore) is still in
state under its old `nodeName`. `node_name` forces a replacement, so once the
declaration follows the guest a deploy plans delete-replaced and
create-replacement for a live guest (a `protect`ed one refuses; the others
are destroyed). `forget` refuses a declared guest and `adopt` skips one that is
in state, so `rehome` does the two for one guest, by resource key:

```sh
fleetkit rehome homelab homelab-guests paypal-demos            # the checks and the report only
fleetkit rehome homelab homelab-guests paypal-demos --apply    # state: drop the entry, adopt it again
fleetkit rehome ... --apply --accept-update                    # when adopt reports import+unrecorded
```

Refused, with nothing changed, unless: the key is a declared container or VM
with a literal `nodeName`; it is in state, on another node; the cluster (the
provider's endpoint and token, read as `forget` does) has its vmid on the
declared node; and the stack's adoption id is `<declared node>/<vmid>`.
`--apply` saves the stack's state (`pulumi stack export`, secrets stay
encrypted, `<state dir>/rehome/<stack>-<time>.json`, mode 0600), unprotects and
deletes that one entry, and runs `fleetkit adopt` for that resource alone, with
all of adopt's checks (the adopted guest `same` in a preview of the real
program, no guest deleted or replaced in any stack of the estate). If adopt
refuses or fails, the saved state is imported back. Nothing real is touched.
A guest whose adoption would update it (`import+update`, or `import+unrecorded`
with `adoption.unrecorded = "apply"`, which reboots it) is refused unless
`--accept-update`; with `"ignore"` the adoption is clean. Run it where the
stack's state is reachable, with no deploy running (Pulumi's lock). CLI only.

## Releasing a dead run's lock (`fleetkit unlock`, `cli/fleetkit_cli/unlock.py`)

A run that was killed leaves its lock on the stack, and every later deploy is
refused with the holder's user, host, pid and time. Once that run is known to
be dead:

```sh
fleetkit unlock homelab homelab-guests           # the report only
fleetkit unlock homelab homelab-guests --apply   # `pulumi cancel`: every lock of this stack
```

Nothing stops a run that is still alive: it would go on writing the state
unguarded. Refused when the state holds pending operations; fails when the
state changed while the lock was released. CLI only.

## GitOps (`fleetkit serve --repo`, `cli/fleetkit_cli/gitops.py`)

The branch is the desired state, and the server deploys it on itself:

- it keeps a bare mirror of the estate repo (`<state>/repo.git`) and runs each
  job from a checkout of one commit (`<state>/checkouts/<sha>`, a shared clone,
  detached; the last few are kept, and one a running job is in is never
  removed, whichever estate's jobs come after it). Nix evaluates a clean tree at a known
  revision, and the job records the sha. What depends on the commit is read
  from that evaluation, the secret roots of a tenant included ("Where sops
  files are looked up");
- a push arrives by polling (`FLEETKIT_POLL` seconds) or by the GitHub webhook
  (`FLEETKIT_WEBHOOK_SECRET`); each estate in `FLEETKIT_DEPLOY_ON_PUSH` whose
  last submitted commit is not the head gets a job for the head. A commit is
  submitted once per estate: a failed deploy is fixed forward, or re-run with
  `POST /v1/deploys {"rev": ...}`. A busy estate is picked up next time;
- `FLEETKIT_PUSH_MODE=preview` plans every push (pulumi preview, colmena build)
  and leaves applying to a person: `POST /v1/deploys {"estate", "rev"}`.

### The deploy branch is the gate

GitHub's free plan has no branch protection on private repos, so "merging is
deploying" cannot lean on it. The server holds the line itself: a job that
deploys (not a preview) must be at a commit on its deploy branch
(`FLEETKIT_BRANCH`, the module's `branch`, default `stable`), or it fails with
`<sha> is not on stable`. Previews may be of any commit. With fleetkit's branch
convention (work lands on `unstable` by PR; `stable` is promoted from it), a
token that leaks through a workflow can preview anything and deploy only what
is already on `stable`. A scoped token ("Scoped tokens", above) is held
tighter: unless its scope says `revs: any`, it can preview only commits on the
deploy branch or a preview branch (with `revs: head`, only their heads), and
it is refused before a job exists.

### From GitHub Actions (`actions/deploy`)

The recommended trigger: CI calls the server, so the server needs no inbound
webhook, no GitHub token and no public address. `actions/deploy` is a
composite action (stdlib Python, nothing to install on the runner):

1. with `tailscale-authkey`, it joins the tailnet the server is on: installs
   Tailscale and runs `tailscale up` with `--login-server` (Headscale) and any
   `tailscale-args` (`--accept-dns=false`, `--advertise-tags=tag:ci`, ...),
   and logs out at the end. Use an ephemeral, pre-authorised key;
2. per estate, `POST /v1/deploys` at the commit (a PR's head, or the pushed
   commit), waiting while the estate is busy; follows the job's events into the
   log; writes the step summary (the plan per stack, the program's store path,
   NixOS, the error); on a PR, comments the same, one comment per estate edited
   in place (the workflow's own `GITHUB_TOKEN`, `pull-requests: write`);
3. fails the step if any estate's job did not succeed.

`examples/github/fleetkit.yml` is the estate repo's workflow: PRs into
`unstable` or `stable` preview, a push to `stable` deploys, and
`workflow_dispatch` runs either by hand. Secrets: `FLEETKIT_API_URL`,
`FLEETKIT_API_TOKEN`, `TAILSCALE_AUTHKEY`; variables `TAILSCALE_LOGIN_SERVER`,
`TAILSCALE_ARGS`. GitHub gives no secrets to PRs from forks, so those are
skipped with a notice: the trust boundary comes from GitHub's secret model.
A push made with the default `GITHUB_TOKEN` starts no workflow; a promotion
merged by a GitHub App (fleetkit's `promote.yml`) or by a person does.

On the server's side (`nixosModules.fleetkit-server`): `branch = "stable"`,
`deployOnPush = [ ]` (the workflow names the estates), `poll = 0`, and
`listen = "0.0.0.0:8740"` with `firewallInterface = "tailscale0"` so the API is
open on the tailnet only. The host joins the tailnet as usual
(`services.tailscale`, with `extraUpFlags = [ "--login-server=..." ]` for
Headscale).

### Pull requests through the webhook

The alternative to `actions/deploy`, for a server GitHub can reach. The same
webhook takes `pull_request` events (subscribe the hook to pushes and
pull requests). Opening, pushing to, reopening or marking ready a PR into the
branch previews each estate at the PR's head commit (the mirror fetches
`refs/pull/<n>/head`; PRs into the deploy branch and into
`FLEETKIT_PREVIEW_BRANCHES`), and the result goes back to the PR
(`FLEETKIT_GITHUB_TOKEN`: statuses and issue comments, write):

- a commit status per estate, context `fleetkit/<estate>`: pending while the
  job runs, then success or failure with the change counts
  (`preview succeeded: homelab-guests: create 1`), linking to the job when
  `FLEETKIT_PUBLIC_URL` is set;
- one comment per estate, edited in place on every push to the PR: per stack
  the create / update / replace / delete / same counts and the program's store
  path, NixOS built, or the error.

With `FLEETKIT_TRIGGER=pr` (the NixOS module's default) a merged PR is what
deploys: its merge commit, reported on the PR in the same comment, and pushes
and polling deploy nothing. With `push`, PRs are previewed and the push to the
branch deploys. A preview that arrives while its estate is busy is queued, not
dropped.

Only a PR from a branch of the same repo, by an owner, member or collaborator,
is previewed. A preview runs the PR's own program with the estate's decrypted
credentials, and a program can point a provider at any endpoint (the Proxmox
token would go wherever `endpoint` says), so a fork or an outside author gets
an `error` status ("not previewed: from a fork") and nothing runs. Keep branch
protection on the branch if your plan has it: merging is deploying (the deploy
branch gate above holds either way).

### Verified runs (`FLEETKIT_TRIGGER=verified`, `cli/fleetkit_cli/runs.py`)

Merging deploys, a reviewer checks the live result, and a second branch
records the last commit that passed. `FLEETKIT_BRANCH` is the integration
branch (e.g. `unstable`, and it must be the repository's default branch:
GitHub lists the merged pull request of a commit only there);
`FLEETKIT_STABLE_BRANCH` (default `stable`) only ever fast-forwards to a commit
a reviewer passed, and is what a failed run returns the estates to. The server
runs one repository, `FLEETKIT_GITHUB_REPO`.

- **Guard.** A merged PR (webhook) or `POST /v1/runs {repo, sha}` is refused,
  and alerted, unless GitHub says `sha` is the merge commit of a pull request
  into the branch whose head has every `FLEETKIT_REQUIRED_CHECKS` green (a
  GitHub Actions job as `<workflow> / <job>`, e.g. `ci / flake checks`, so two
  workflows sharing a job name stay apart; the bare job name also matches while
  only one workflow has it; a status context or another app's check by its own
  name; when two apps report a name, the worst wins), descends from stable, and is newer
  than the last commit a run deployed. The payload is not trusted, GitHub is
  asked.
- **The whole range.** A run covers `stable..sha`, and every first-parent
  commit in it must pass the same guard, asked again when the run starts: a
  direct push, or a refused merge whose required checks are still not green,
  that a later green merge carries stops the run as `needs-operator` before
  anything runs. A merge refused only because a check had not finished (the
  relay is sent at merge time) rides along once it is green. A refused run
  records why in `reason`. Rebase merges are refused for the same reason (only their last
  commit is the PR's merge commit).
- **One run per repository.** Merges that arrive during a run queue; the next
  run takes the newest (an older arrival never replaces a newer one, and a
  merge already queued or running, delivered twice, is ignored). So the relays
  are batched: merges queued behind a newer one get no run of their own, and
  the newest one's run deploys and reviews them all, their tickets included.
- **Preview first, both ways.** Each estate (`FLEETKIT_DEPLOY_ON_PUSH`) is
  previewed; a delete, a replace, a guard refusal, or any change to a resource
  matching `FLEETKIT_PROTECT` (`<stack>/<key>` globs, required) stops the run as
  `needs-operator` before anything is applied. The rollback of a failed run
  passes the same gate.
- **NixOS: protected nodes by their toplevel.** A run applies Colmena only to
  the nodes `FLEETKIT_VERIFIED_ON` names (plain node names; `@tags` and globs
  are refused); unset, a run has no NixOS stage. The Pulumi plan says nothing
  of a NixOS change, so each preview also compares, per named node, the
  toplevel the commit builds (`colmena eval`) with the one the node runs
  (`readlink /run/current-system` over `colmena exec`; nothing changes). A
  protected node (tagged `mainnet`, or whose name or a tag matches the last
  segment of a `FLEETKIT_PROTECT` pattern) whose toplevel would change, or
  whose live one cannot be read, stops the run as `needs-operator` before
  anything is applied; so does a preview that did not compare. A protected
  node whose toplevel does not change is left out of the apply, so a run never
  touches it (nor uploads its `deployment.keys`). The run's log names the nodes
  whose toplevel changes. The rollback passes the same check. A real change to
  a protected node therefore goes through a person: deploy that node by hand at
  the run's commit (`POST /v1/deploys` with `rev` and `on`), then
  `resolve` the run with `accept`; its preview now finds the node unchanged.
  Only the server's own runs set `compare`; a scoped token may not.
- **Deploy, then review.** Every estate is deployed, then `review.requested`
  goes to the runner adapter with the range and the ticket keys that prefix its
  commit subjects (`KEY-1: ...`).
- **Verdict.** `POST /v1/runs/{id}/verdict {verdict, evidence}`. `pass`
  fast-forwards stable, comments the evidence on each ticket and sets it done;
  a ticket labelled `needs-measurement` (its effect shows only over time, or
  after a step by hand), or named in the verdict's `keep_open` (the reviewer
  found its change not live yet, e.g. on a host the server does not deploy),
  gets the comment and keeps its state.
  `fail` redeploys the stable commit, pushes `fleetkit/revert-<run>` (one
  commit on the branch head restoring the range, titled with the run's ticket
  keys) and opens its PR, reopens each ticket with the findings and a link, and
  dispatches `work.requested`. The queue waits until the revert PR's merge
  arrives; a person or an agent merges it, its checks gate it like any merge,
  and a revert left unmerged past the timeout is alerted. A ticket labelled
  `no-auto-revert` (or one the tracker cannot read or does not find: it might
  be), a revert that
  does not apply, or a rollback the gate stops waits for a person instead. The
  run after a merged revert does not review the reverted tickets; when it
  deploys stable's own tree and nothing else, it passes by itself.
- **Timeout.** No verdict within `FLEETKIT_REVIEW_TIMEOUT` seconds (1800):
  `timed-out`, alerted, the queue stops. Nothing is reverted.
- **A person decides.** `POST /v1/runs/{id}/resolve {note, accept, stable}`
  moves a stopped queue on: `accept` vouches for the run's range (the commits
  the guard refused, or a run cut off part way) and queues its commit again;
  `stable` fast-forwards stable to the run's commit (verified by hand), only
  when every estate runs that commit (not during or after a rollback, not
  before an apply) and never for a run the reviewer failed. A destructive change is applied by the operator with
  `POST /v1/deploys` and its `allow_*` names, then resolved with `stable`. `POST /v1/runs/{id}/review` asks for a verdict again (a
  timed-out run too). `GET /v1/runs?state=` lists.

Tokens: the trigger and `resolve` take the unscoped token; reading runs,
`review` and `verdict` also take a scoped token with `runs: "review"` (with
`infra` and `nixos` at `none` it cannot deploy: give the reviewer that one).
Adapters (`adapters.py`): tracker `FLEETKIT_TRACKER=jira` (`FLEETKIT_JIRA_URL`,
`_USER`, `_TOKEN(_FILE)`, `FLEETKIT_TICKET_PATTERN`, `FLEETKIT_TICKET_DONE`,
`FLEETKIT_TICKET_REOPEN`); runner `FLEETKIT_RUNNER=exec:<command>` (the event
as JSON on stdin; it runs on the deploy server with `PATH`, `HOME`, `LANG` and
the names in `FLEETKIT_RUNNER_ENV` only, so it should hand off to another host:
a reviewer never runs on the server) or an `http(s)://` URL the event is POSTed
to (`FLEETKIT_RUNNER_TOKEN(_FILE)`); alerts to `FLEETKIT_NTFY_URL`
(`FLEETKIT_NTFY_TOKEN(_FILE)`). The GitHub token needs contents and
pull-request write: it moves stable and opens reverts, and the mirror's URL
must accept the revert branch's push.

**The reviewer** (`fleetkit reviewer`, `cli/fleetkit_cli/reviewer.py`) is an
http runner target. On `review.requested` it reads the run with the reviewer
token (`GET /v1/runs/{id}`, `GET /v1/runs/{id}/diff`: the range's commits,
diff and tickets, so it needs no access to the repository, and the events of
the run's deploy jobs), lays them out in a directory and runs headless Claude
Code there with the plugin's `review-run` skill (`plugin/`) and the site's
notes; only claude's structured output (`{verdict, evidence}`, a JSON schema,
no error) is a verdict, and the reviewer posts it. The agent runs as another
user than the service (`fleetkit reviewer --agent`, a spool directory between
them), with the model's credential and no token; its Bash runs only
`fleet-ssh <host> <command>` (no ssh options) and `fleet-get <url>` (GET,
allowed prefixes), with no settings, no MCP servers and a fresh config
directory per run. An agent that fails, times out or answers nothing valid
posts no verdict, so the run times out and nothing is reverted.
`nixosModules.fleetkit-reviewer` (`services.fleetkit-reviewer = { enable;
server; listen; openFirewall; environmentFile; agentEnvironmentFile; notes;
ssh.user; ssh.keyFile; ssh.hosts; get.allow; model; timeout; agent; }`) runs
both; put it on a host of its own, give the hosts' account no sudo and its key
`restrict`, and point the server's `FLEETKIT_RUNNER` at `http://<host>:8741/`.

`nixosModules.fleetkit-server` runs it as a hardened systemd service
(`services.fleetkit = { enable; repo; branch; previewBranches; deployOnPush;
trigger; pushMode; poll; publicUrl; listen; firewallInterface; environmentFile;
tokens; }`). The host holds
what deploying needs (the age key, Colmena's SSH key, a read-only deploy key,
the Pulumi passphrase, the API token and webhook secret), all from
`environmentFile`, none in the store: treat it like an operator's machine, and
put a TLS proxy in front of anything but loopback.

Scoped tokens are options, one attribute per name, with the fields of "Scoped
tokens" above (`hives = null` means the estates' names):

```nix
services.fleetkit.tokens.tenant-ci = {
  tokenFile = config.sops.secrets."fleetkit/tenant-ci".path;  # a string; readable by the fleetkit user
  estates = [ "tenant" ];
  infra = "preview";
  nixos = "apply";
  goals = [ "dry-activate" "switch" ];
};
```

They are rendered to a file in the store (`services.fleetkit.tokensFile`, given
to the service as `FLEETKIT_API_TOKENS_FILE`) that holds names, scopes and the
*path* of each `tokenFile`. A value cannot come through the store: `tokenFile`
is a string naming an absolute path outside it (a path value, which Nix would
copy in, and a store path are refused at evaluation), or the token is given as
`sha256`, its digest. The unscoped token is still `FLEETKIT_API_TOKEN_FILE` in
`environmentFile`.

### Tested

- `cli/tests` (in the package build, offline): the API with a fake runner
  (auth, lifecycle, events and stream, 409, failure, cancel, bad requests,
  restart recovery); scoped tokens on a server with a local git repo (each
  refusal is 403 on its field and leaves no job and no file: another estate,
  another estate's hive, the Pulumi stage outside a preview, a goal outside
  the list, a rev that is on neither branch, is no commit or looks like an
  option, for previews as well, every `allow_*`, `targets`, `refresh`; reads
  and a cancel of another estate's job are 404 with the body of an unknown id
  and the job keeps running; the list and `/v1/estates` are filtered; the
  GitOps routes are 403; what the token may do runs, with `by` and the rev
  pinned to the commit; a request model with a field the scope code does not
  know is refused; a request that runs no stage is refused before the repo is
  fetched, for a token that may run nothing and for one that may run both;
  `revs: head` refuses history by every name for it, for previews as well,
  and what was the head once the branch has moved; a checkout a running job
  is in survives more deploys of another estate than checkouts are kept, and
  is pruned afterwards; a fault in the check is 500 and no job, not a "failed
  fetch"; every digest is compared whichever matches; twenty-five malformed
  tokens files (the digest of the empty value among them), a missing one,
  two tokens with one value, and an unscoped value that differs from a scoped
  one by whitespace only each stop `fleetkit serve` with an error that has no
  value in it; no value or digest in any response, record, event log or log
  line; the file the NixOS module renders loads); GitOps on a local git repo (one submission per commit, a
  busy estate skipped, checkouts at the commit, the webhook's signature, a rev
  through the deploy API); pull requests against a fake GitHub API (previews
  at the PR head, statuses, one comment edited in place, forks, untrusted
  authors, drafts and other bases not previewed, deploy on merge with
  `trigger = pr`, a busy estate's preview queued); redaction.
  With a fake
  engine (`cli/tests/fakes.py`: real Automation API event objects, a state, a
  set of live resources, update plans, `protect`, signals): the guard refuses
  each gated op on a guest and lets it through when named, lists and allows a
  non-guest replace, refuses a program with `import`, refuses the whole job
  when a later stack's plan is refused; every `up` runs the plan of its own
  preview and none runs without one; an `up` that leaves its plan is refused
  with the values withheld; unnamed guests are protected in a copy and the
  estate's file is not touched; protect alone, and the tripwire alone, stop an
  unplanned replace; a named delete of a guest the state protects is
  unprotected, re-planned and applied; an API cancel signals the engine, never
  calls `pulumi cancel`, and the job says which steps finished; another render
  between a deploy's plan and its up changes nothing; a program or a plan
  file changed in between is refused; the settings file is kept and copied
  in; names are scoped to a stack and an ambiguous one is refused before any
  engine runs; `adopt` picks what to adopt (in state, not in state,
  unresolved, `--id`), changes nothing without `--apply`, refuses an
  unaccepted update and any create / replace / delete, refuses an id that is
  in state under another URN, keeps `import` to a temporary program that is
  gone afterwards (also when the engine raises, and on SIGTERM / SIGHUP /
  SIGINT), sweeps what a kill left, reports a `false` live value with both
  sides, reports an absent resource as `absent` and the rest completely,
  classes unrecorded properties and secrets, applies a difference in
  provider-local settings only (`import+local`) without an acceptance and
  refuses it as before when another property differs too, for the listed
  properties of the two guest types only (twelve hand mutations of that
  classification are each caught), and fails when the preview after
  the adoption still differs or deletes a guest. Thirty-five hand mutations
  of the fixes for the plan binding, the cancel, protect, the run directories
  and the duplicate-id check are each caught.
- `tests/pulumi_nix.sh` (gate): Pulumi.nix good and bad cases above; a
  hand-written `adopt` and `adoptUnresolved`; `options.import` refused with the
  error that names `adopt`.
- `tests/fleetkit_server.sh` (gate, evaluation only): every option of
  `services.fleetkit` has a description; `tokens` renders to exactly the file
  the server's tests load (`cli/tests/tokens-module.json`); a `tokenFile` that
  is a path value, a store path or relative, a token with both or neither of
  `tokenFile` and `sha256`, an unknown goal, `infra` or `revs`, a name the
  server would refuse at start (a reserved one, one with a space, one that
  starts with punctuation, one of 65 characters) and the digest of the empty
  value are refused.
- `cli/tests/test_real_pulumi.py` (in the package build; the **real** engine,
  offline: a file backend in a temp dir and the `random` and `tls` providers
  that ship with `pulumi-bin`; a test that cannot run prints a `SKIPPED`
  line with why): a create, a refused and a named replacement and a named
  delete of a protected "guest" (a `RandomString`) through plan-bound ups; a
  program changed after the plan refused by the engine itself, with the
  secret value it prints kept out of events and errors; a cancel in the
  middle of an `up` of eight chained RSA keys stops the engine after the step
  in flight, with the lock still held right after the signal and released by
  the engine, `pulumi cancel` never run, and the next deploy finishing the
  rest; another render and preview between a deploy's plan and its up, and
  one salt and decrypting secrets from every later directory; an adoption
  with real import events (a failing import that does not cut the others
  short, a clean import bound to its plan with `--target`, the same id under
  a renamed key refused, a differing declaration reported with both values);
  a second cancel with a provider call in flight ends in a kill, with the
  lock left and reported; the engine's `detailedDiff` reaching the plan (the
  kubernetes provider rendering YAML to a directory).
- `tests/guest_types.py` (gate) and `cli/tests/test_guests.py`: the type lists
  and the provider-local properties against the pinned provider's name map:
  every token in exactly one list,
  none stale, and the gate itself failing on a name map with one more type.
- `cli/tests/test_review2.py` (fake engine, and no engine) and
  `cli/tests/test_real_review2.py` (the real engine, offline), for what the
  second review found: a pending operation refuses preview and deploy, and a
  stop with a step in flight says what to check; the state protects unnamed
  guests before the first plan of a deploy (not of a preview), also one the
  estate protects although it is named, and a state that cannot be protected
  fails the deploy; a named delete whose up fails, is cancelled, or whose
  second plan differs leaves the guest protected, and a failure to protect
  again is in the error, an event and the result; the delete of a guest held
  by a second state entry (same stack, another stack, another token of the VM
  family) is refused without a flag, named or not; HA resources gated, their
  create too; the create of a guest that has an adoption id refused unless
  named with `--allow-create` (bare, with its stack, ambiguous across two
  stacks, from the CLI), one without an id and a pool created as before; an unknown proxmox type refused; `absent` only for the engine's
  exact words, eight messages; an absent guest refusing `--apply` unless
  accepted, an absent pool not; two to-do entries with one id, in one stack
  and across two; an id held by an unselected stack of the estate; the other
  stacks previewed after an adoption; the temporary program leaving `protect`
  of what is in state as it was; a run directory with a held lock not swept
  whatever its pid, and swept once the lock is free; the kill of a session
  reaching a child in another process group. With the real engine: an RSA
  key of 16384 bits in flight when the run is cancelled twice, the engine
  killed, and no `pulumi-resource-*` or `pulumi-language-*` process of its
  session alive afterwards (read from `/proc` by the test itself); the
  `creating` entry that leaves in the state refusing the next preview and
  deploy, and the deploy creating the key once after the entry is removed by
  export and import; first contact with a state nothing protects, the plan
  check switched off: the engine refuses the replace; a named delete whose up
  fails on another resource: both guests protected again; two keys with one
  id and an id another stack holds, both refused before any engine run; a
  state with one id under two keys: the delete refused without a flag, and
  clean after `pulumi state delete`; an adoption whose dependency is in state
  unprotected: still unprotected afterwards; two guests declared with
  adoption ids, one adopted: the create of the other refused by name, then
  adopted instead, or created when named, and a guest without an id created
  all along. Thirty-two hand mutations of these fixes (each undoing one
  piece) are each caught by a test here, eleven of them also run against the
  real-engine tests.
- `tests/pulumi_nix.sh` (gate): Pulumi.nix good and bad cases above;
  `secretRoots` empty by default, the argument, the module option and a
  stack's own adding up, and the program file the same store path with them.
- Secret roots: `tests/pulumi_secret_roots.sh` (gate; real `nix`, path
  inputs): an estate repo at three commits, a tenant flake input as
  `secretRoots` at two of them, each checked out alone and evaluated with the
  runner's own expression: each commit's root is its tenant's source, on disk,
  with that tenant's file; the commit that declares none has none.
  `cli/tests/test_secret_roots.py` (fake engine; one case with the real
  engine, offline): the engine's project dir links the file under the declared
  root; the order checkout, declared, environment; `FLEETKIT_SECRET_ROOTS`
  still added; a relative root; a root that is not a directory refused by name
  with no engine call, also for a stack that reads no file; a backend's
  secret found under a declared root by a deploy and by an adoption (the
  estate's other stacks too); GitOps jobs at commits A, B, A and one that
  declares none, each with its own commit's roots and one evaluation per job.
  Eighteen hand mutations (each undoing one piece, in the runner and in the
  Nix) are each caught. Not run: a tenant's real sops files with real `sops`,
  and a server deploying a real estate with a tenant.
- `tests/deploy_e2e.sh` (networked, not a gate): a throwaway estate git repo
  whose pulumi.nix imports the model's stack and adds one composed from it;
  real pulumi previews of both, with state in PostgreSQL and garage
  (`E2E_PG_URL`, `E2E_S3_*`; local otherwise) from sops-encrypted credentials,
  the password-bearing URL never in the events; colmena called on the hive;
  then the server in GitOps mode: a sync plans the head, a signed webhook plans
  the next commit, a bad signature is 401, a pull request is previewed at its
  head and reported (statuses, and a comment with the real plan) to a
  stand-in GitHub API; then the action's client (`actions/deploy`) on the same
  server: a PR preview with its summary and comment, a deploy of a commit not
  on the branch refused, one on it run, a fork's PR skipped; then a scoped
  token whose value is in a file of its own: the Pulumi stage, a Pulumi
  preview, the goal `switch`, the estate's default hive, another estate, a
  commit off the branch (for a preview too), `allow_delete` and both GitOps
  routes are each 403 on their field and make no job, a Colmena
  `dry-activate` of a node of its hive at a commit on the branch runs with
  `by: tenant` and the rev pinned, `/v1/estates` names its estate only, and
  neither the value nor its digest is in the server's log or a job; real
  colmena evaluates the hive file. The action's tailnet step is checked by shellcheck
  and the example workflow by actionlint; neither ran on GitHub.

Not tested: `pulumi up` or `colmena apply` against real hosts, a linode bucket,
and the estate repo's own data; `tests/deploy_e2e.sh` was adapted to the run
directories but not run again. The guard and `adopt` ran against the fake
engine and against the real engine with the `random` and `tls` providers, not
against Proxmox or GitHub. What that leaves open, each with how to check it
live on a throwaway guest:

- **The engine's words for an import id that does not exist, with the bpg
  provider.** `absent` now needs exactly `resource '<id>' does not exist`
  (with or without `Preview failed: `). That form is the engine's and was
  seen before; no offline provider returns "not found" for an import, so it
  was not re-run here against a real engine. If the form differs, the result
  is `error` (a refusal), never a silent `absent`. Check: `fleetkit adopt
  <estate> --id <throwaway-key>=<node>/<a vmid nothing has>`; expect
  `absent`, and with `--apply` the refusal that names `--accept-absent`.
- **Whether killing the bpg provider plugin stops the Proxmox task it
  started.** The kill now reaches the plugin; a task already handed to
  Proxmox (a clone, a create) runs on in Proxmox whatever happens to the
  plugin. That is what the pending operation and its refusal are for.
- **`pulumi state protect` against a `pg` or `s3` backend, and with a stale
  lock present.** Seen with the file backend only, and never with the lock a
  kill left in place; if it fails there, the run says which guests are left
  unprotected.

- **The events of the bridged bpg and GitHub providers for an import whose
  inputs differ.** Seen with `random`: an `import` step, then the steps of the
  change with `old` = live, `new` = declared, `diffs` = top-level keys, no
  `detailedDiff`. An in-place `update` after an import could not be made
  offline (every `random` change is a replacement). Check: `fleetkit adopt
  <estate> --resource <throwaway-ct> --json` with one property declared
  wrong; the entry must be `import+update` with that path, `live` and
  `declared` both set.
- **Where a `false` live value is.** The fix reads it from the state the
  import read when the inputs leave it out; that the bridge puts it there for
  `github_repository.allow_rebase_merge` is the report's observation, not
  re-run. Check: adopt a repository with rebase merging off and no
  declaration of it; `allowRebaseMerge` must show `live false`.
- **`unrecorded` for `cpu`, `memory`, `vmId`, `timeoutStart`,
  `scsiHardware`.** Classified by "no live value in what the import read". If
  the provider does record one of them, it is reported as `real` with its
  value, which is right too. Check: adopt a throwaway container declared
  exactly as it is; expect `import+unrecorded` naming those paths, and
  `--accept-update` rebooting it once.
- **`adoption.unrecorded = "ignore"` on a VM, and on a container whose cpu or
  memory is not the provider's default.** The container list was seen on one
  container; the VM list (`cpu`, `memory`, `scsiHardware`, `agent`,
  `operatingSystem`, `efiDisk`) and the conditions under which either read
  records a block are from the source. Check: a throwaway VM (running, 1 core,
  512 MiB, no agent, no `scsihw` line) and a throwaway container with 2 cores,
  each declared as it is with `adoption.unrecorded = "ignore"`; `fleetkit
  adopt` must report `import` (the container: `import+local` with
  `timeoutStart` only), `--apply` must leave no task on the node
  (`pvenode task list`) and the guest's uptime unbroken, and `fleetkit preview --refresh`
  must be all `same`. Then set `"apply"` on it: the preview must name exactly
  the ignored properties, and the deploy reboots it once.
- **`import+local` on a VM.** The VM's eight timeouts are from the source.
  Check: declare `timeoutStartVm` on a throwaway VM by hand (a Pulumi.nix
  stack), adopt it; expect `import+local` and no task on the node.
- **How the provider says "does not exist".** `absent` is an error on the
  resource that matches `does not exist`, `not found` or `404` (the engine's
  own `resource '<id>' does not exist` among them); the message is kept in
  `detail`. Check: `fleetkit adopt <estate> --id <key>=<node>/<unused vmid>`
  must report `absent` and exit 0; a wrong API token must be `error`.
- **`protect` on a real guest.** A `protect` change alone was a `same` step
  with `random`; that the bpg provider plans no update for it is assumed
  (protect is the engine's, not the provider's). Check: `fleetkit preview` of
  an unchanged estate after the first deploy with this runner must be all
  `same`.
- **A guest's state id.** The duplicate check takes a container's state id to
  be its vmid and its adoption id `<node>/<vmid>`. Check: `pulumi stack
  export` after adopting the throwaway container (`id`, `importID`), then
  rename its key and run `fleetkit adopt`: it must be `duplicate`.
- **Drift with `--refresh` under a plan.** Check: change a throwaway
  container's description by hand, `fleetkit deploy --refresh`; either the
  preview shows the update (refused unless named) or the `up` is refused as a
  violation. It must never apply an update the plan did not list.
- **What a killed engine leaves on Proxmox.** The first signal lets the step
  in flight finish (seen); after a second the process group is killed, and
  whether a `pct create` or `vzdestroy` already sent completes is Proxmox's
  affair (the task runs on the node, not in the provider). Check: cancel twice during the create of a throwaway
  container, then `pct list` and `fleetkit preview`.
- **Other backends.** Update plans, the lock and the salt were exercised with
  the file backend only; PostgreSQL and S3 use the same self-managed (diy)
  code in Pulumi, so the same is expected. Check: the cancel test's scenario
  (`POST .../cancel` during an `up`) against the PostgreSQL backend, then
  `pulumi stack export` and a second deploy.

## The compiler (`lib.toPulumi`)

- `lib.toPulumi { tf; project; adopt ? { }; }` translates the provider-argument
  stage into a [Pulumi YAML] program, as a Nix attrset; the runner writes it as
  JSON (above).
- `lib.mkPulumi { fleet; estate; adopt ? false; }` and
  `lib.mkGithubPulumi { fleet; estate; adopt ? false; }` are `toPulumi` over
  `lib.internal.guests` and `lib.internal.github`. Every model error those
  raise (two sites, offsite guest, missing token) surfaces unchanged.
- With `adopt` (a map from Terraform type to `name: args: "<id>"` or
  `{ unresolved = "<why>"; }`; `true` on the two wrappers selects the kit's
  maps, `lib/pulumi/adopt.nix`) each resource also carries `adopt` or
  `adoptUnresolved` beside `type`. That is the Pulumi.nix resource shape, what
  `fromModel` hands to `lib.pulumi.stacks`; it is not a `Pulumi.yaml`. Without
  it the result is the program alone. Neither ever has `import`.
- The stage keeps the pinned Terraform providers' own argument names because
  those providers are what runs (through the bridge), and their schemas are
  what the guest model is checked against (`docs/guest-provider-map.md`).

## Providers: the same binaries, at the same pins

Each Terraform provider runs through Pulumi's `terraform-provider` bridge,
parameterised with the exact source and version the render pins:

```yaml
packages:
  proxmox: { source: terraform-provider, version: 1.4.0, parameters: [bpg/proxmox, 0.115.0] }
  sops:    { source: terraform-provider, version: 1.4.1, parameters: [carlpett/sops, 1.4.1] }
  ansible: { source: terraform-provider, version: 1.4.0, parameters: [ansible/ansible, 1.5.0] }  # the Ansible add-on only
```

So the provider code that runs is the code the guest model is already checked
against (`providers/schemas`), not a separately versioned Pulumi port
(muhlba91/pulumi-proxmoxve lags bpg, and there is no first-party sops package).

The bridge renames fields, and not only by camelCasing:

| Terraform | Pulumi | rule |
|---|---|---|
| `network_interface` (list) | `networkInterfaces` | lists are pluralised |
| `disk` (one-item block, container) | `disk` object | one-item lists become objects |
| `disk` (list, VM) | `disks` | |
| `id` (SDKv2 optional+computed) | `teamId`, `githubIssueId` | an input `id` becomes `<resource>Id` |
| `${github_team.x.id}` | `${x.id}` | a reference to `id` is the Pulumi resource id |

`tests/gen_pulumi_names.py` pairs each pinned Terraform schema with the
bridge's Pulumi schema (`providers/pulumi/schemas`, from
`pulumi package get-schema terraform-provider@1.4.0 <source> <version>`) and
writes `providers/pulumi/names/<provider>-<version>.json`. Every Terraform name
of all four pinned providers (116 + 88 + 4 resources, 171 data sources) is
matched. `lib/pulumi.nix` reads only the name maps, and an argument they do not
know fails evaluation.

## Translation

| Terraform JSON | Pulumi YAML |
|---|---|
| `resource.<type>.<name>` | `resources.<name>`, logical name = Terraform name (key `<name>_<type>` plus `name:` when two types share a name, e.g. GitHub's `org`) |
| `provider.<p>` | `resources.provider-<p>` (`pulumi:providers:<pkg>`), set as `options.provider` |
| `data.sops_file.<n>` | `variables.sops_file_<n>: fn::invoke sops:index/getFile:getFile` |
| `${data.sops_file.n.data["k"]}` | `${sops_file_n.data["k"]}` |
| `lifecycle.prevent_destroy` | `options.protect` |
| `lifecycle.ignore_changes` | `options.ignoreChanges` (renamed paths) |
| `depends_on` | `options.dependsOn` |
| `ansible_playbook` (any) | `options.replaceOnChanges: ["*"]`: the provider's update replays the arguments of its create (`docs/addons.md`) |
| `locals` | `outputs` |
| `count`, `for_each`, provisioners, other lifecycle keys | refused with a throw (none are rendered on `unstable`) |

## What was verified

- `tests/pulumi.sh` (in `tools/gates.sh`, fidelity; offline): renders every
  tf-mini estate and gh-mini both ways and checks each Pulumi program against
  the pinned Pulumi schemas directly (not through the name maps, so a wrong map
  is caught). It checks that properties and list/object shapes exist, that
  resources match the Terraform render one to one by token and logical name,
  that `prevent_destroy` becomes `protect`, that packages are the bridge at the
  pins, that every reference resolves, and that provider credentials are sops
  invoke references. It also checks that `split`/`offsite` are refused with
  a message naming mkPulumi and that the name maps match their generator. No
  render has an `import`, with `adopt = true` either; and as Pulumi.nix stacks
  the fixtures' `adoptIds` and `adoptUnresolved` are, key by key,
  `tests/fixtures/adopt-expected.json` (`tests/pulumi_adopt.py`; gh-mini also
  with `tests/fixtures/gh-adopt`, which renders all fifteen GitHub resource
  types), every resource has an id or a reason, and neither the program nor its
  store file names `import` or `adopt`. Eight
  hand mutations (shape flips, a typo, a literal token, a lost protect, a
  missing resource, a wrong pin, a dangling reference) are each caught.
  The estate `gaps` (every option for adopting existing guests) is rendered
  both ways too: `idmap` becomes the list `idmaps`, `efi_disk` the object
  `efiDisk`, `console` is absent, and each `lifecycle.ignore_changes` must be
  an `options.ignoreChanges` of the same length whose paths start at an input
  property (`clone`, `description`, `operatingSystem`); `outputs` must be the
  render's locals; a string, number or boolean of the wrong type fails.
  The estate `quiet` (`adoption.unrecorded`) is rendered both ways: a
  container and a VM that take the estate's `"ignore"` carry exactly the
  arguments of their kind under `ignore_changes` / `ignoreChanges` (each a
  name of the pinned schema), a container that already ignores `cpu` gets it
  once, a container and a VM set back to `"apply"` carry none, and
  `fleet.report.unrecordedIgnored` lists the three; a value other than the two
  fails evaluation. The renders of `mini`, `tenant`, `bare` and `gaps` are
  byte for byte what they were before the option existed.
- `tests/pulumi_preview.sh` (networked, not a gate): `pulumi install` and
  `pulumi preview` of the mini estate with a file backend and a throwaway age
  key. It plans all four resources plus the provider as creates, decrypts the
  token through the bridged sops provider and shows it only as `[secret]`. A
  misspelt property (`vmid`) fails the preview, so the preview really is a type
  check.

Not verified here: an actual `pulumi up` against Proxmox, any adoption id
against a live provider (the formats are the provider's documented ones; no
import was run), a GitHub preview (the provider authenticates against the GitHub
API at configure time), and the estate repo's real renders (its tenant input is
a private repository this environment could not fetch).

## Differences that matter

- **Secrets in state.** Pulumi keeps provider inputs and the sops invoke
  result in state, encrypted by the stack's secrets provider (passphrase, KMS
  or Vault; not age). OpenTofu keeps `data.sops_file` results in state in
  plain text unless its state encryption is configured. So this is a gain, but it needs one more key: a passphrase kept
  in SOPS (`PULUMI_CONFIG_PASSPHRASE`) is the age-only option.
- **State backends.** See "State backends" above.
- **Pulumi Cloud is the default.** Without `PULUMI_BACKEND_URL` or
  `pulumi login`, some commands fall back to Pulumi Cloud; in this experiment
  `pulumi package add` created an ephemeral Pulumi Cloud agent account. A
  runner must always set the backend.
- **Plugins are fetched, not built by Nix.** `pulumi install` downloads the
  bridge from get.pulumi.com and the provider binaries from the OpenTofu
  registry, the same trust and hermeticity as `tofu init` today. Pin the bridge
  version: resolving "latest" goes through api.github.com. nixpkgs has
  `pulumi-bin` and the Terraform providers (`terraform-providers.*`), but not
  the bridge, so a fully Nix-built plugin cache would need a derivation for
  `pulumi-terraform-provider`.
- **Parameterised packages need `pulumi install`** before `preview` or `up`.
- **Moving an existing estate.** Adoption ids are data, not program: every
  stack exposes `adoptIds` (computed from the model by `fromModel`:
  `<node>/<vmid>`, `<pool_id>`, the GitHub ids above) and `adoptUnresolved`
  (what the model cannot say). `fleetkit adopt` uses them once, to import what
  is already deployed into the stack's state; the program it then previews is
  the one every later `up` runs, with no `import` in it, so there is nothing to
  remember to remove. Terraform state is not converted.
- **Moving an existing estate.** `fleetkit adopt <estate>` ("Adopting what
  already exists"): the bpg import ids come from the model (`<node>/<vmid>`,
  `<pool_id>`) as each stack's `adoptIds`, and the report is the
  model-versus-live check. `options.import` in a program is not the way: on a
  real container the first `up` imported it and updated it in place (a
  reboot), and the next, with `import` still there, destroyed it (issue #61);
  the runner now refuses such a program. Terraform state is not converted.
- **No lxc-conf companion.** The Pulumi path renders nothing for
  `lxcExtraConf`: there is no `terraform_data` and no provisioner (toPulumi
  refuses provisioners). An existing guest keeps its raw lines, which the
  provider neither reads nor writes (`lxc.idmap` excepted: that is the typed
  `idmap`). A guest created from scratch by Pulumi has none of them until they
  are written into `/etc/pve/lxc/<vmid>.conf` by hand. The guests concerned are
  the stack's `outputs.fleet_unrendered_companions`; their `description` is
  under `ignoreChanges`. See `guest-model.md`, "Adopting existing guests".
- **What an import does not record.** A guest with `adoption.unrecorded =
  "ignore"` carries those arguments in `options.ignoreChanges`: adopted
  without a reboot, and not updated for them until it is `"apply"` again
  (`guest-model.md`, "Adoption without a reboot").
- **`clone` on an adopted guest.** An import records no `clone`, and every
  member of the block forces a replacement, so a guest that declares
  `source.clone` carries `clone` in `options.ignoreChanges`: used at create,
  not compared afterwards.
- **Ordering, both engines.** A guest's `pool_id` is a plain string, not a
  reference to the pool resource, so neither engine orders the pool first on a
  fresh create. It is unchanged here, to keep the two renders equal.

[Pulumi YAML]: https://www.pulumi.com/docs/iac/languages-sdks/yaml/
[issue 61]: https://github.com/jeirslab/fleetkit/issues/61
