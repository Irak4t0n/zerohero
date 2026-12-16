# 0Hero

One-tap updater for every app installed from the **CardputerZero App Store**.

![0Hero update list](assets/screenshots/list.png)

The Store updates apps one at a time. 0Hero checks everything you installed against the official registry, shows what's out of date, and updates all of it with a single press of Enter. Apps you install later are picked up automatically, because 0Hero reads the Store's installed list every time it runs.

## Use it

On the device, open **0Hero** from the launcher.

| Key | Action |
| --- | --- |
| Enter | Update everything listed |
| R | Check again |
| ↑ / ↓ (or F / X) | Scroll |
| Esc | Exit (disabled while an install is running) |

Over SSH:

```sh
zerohero           # list available updates
zerohero --apply   # install them all
```

## How it works

0Hero adds no package logic of its own. For each app it drives the Store's own transaction flow, so the Store's records stay correct:

1. `M5CardputerZero-AppStore --prepare-package upgrade <uuid>` downloads and verifies the `.deb` (MD5/SHA-256 from the registry) and records a pending transaction.
2. The Store's root helper (`--package-helper`, run through `sudo`) installs the package, resolves any new dependencies, and marks the transaction complete.
3. `--finalize-package upgrade <uuid> <tx>` checks the real dpkg state and updates the Store's installed list.

If a transaction was left unfinished by a crash or power loss, 0Hero first asks the Store to reconcile it (`--repair-package-transaction`). If one app fails, the rest still get updated, and the summary screen lists the failures. 0Hero updates itself last, so a self-update never cuts a run short.

## Requirements

- CardputerZero running APPLaunch and the App Store
- Wi-Fi
- `sudo` for the desktop user. The CardputerZero default account has it without a password. On an account where `sudo` asks for one, use `zerohero --apply` in a terminal, which asks for it (see [sudo](#sudo)).

## Build

```sh
./build.sh    # produces build/zerohero_<version>_all.deb, the icon and the screenshots
```

Then publish it with the CardputerZero AppBuilder: `czdev login`, then `czdev publish --deb build/zerohero_1.0.0_all.deb`.

## License

MIT © 2026 Irak4t0n

## What 1.0.3 changed

- **An update check is no longer mistaken for an install.** With an update
  checker installed (one that runs `apt-get -s upgrade` in the background),
  0Hero took that check for an install in progress. An update that had been
  interrupted was then not finished, and every later update ended with "The
  Store has an unfinished transaction" for as long as the check ran, which on a
  busy Cardputer Zero was a quarter of an hour after each start. Only a real
  install (dpkg, or apt installing or removing something) now counts.

## What 1.0.2 changed

- **Password accounts.** `zerohero --apply` asks for the `sudo` password where
  one is needed, instead of stopping (see [sudo](#sudo)).
- **Systems set to a non-UTF-8 text encoding.** On a system set to EUC-JP,
  Big5, GB2312, EUC-KR or GB18030, 0Hero could not read the Store's catalog and
  reported nothing to update. It now reads and writes UTF-8 whatever the system
  is set to.

## What 1.0.1 changed

- **Shows why an update failed.** The finished screen gives the reason for each
  failed app (move with the arrows), and says what to do when that is known.
- **Works on any Store server.** The list of apps is read from the catalog the
  Store itself is using (Auto, Default or CN), so ids always match. 1.0.0 read
  the default registry only and got "app not found" on some devices.
- **Trusts no file names.** Installed versions come from dpkg, versions are
  compared the way dpkg compares them (`0.1.0-rev11` is newer than
  `0.1.0-rev10`), and a downloaded package is checked by the name and version
  written inside it. 1.0.0 could never update an app whose file name spelled
  its version differently (`0.0.2~dev0` in the catalog, `0.0.2.dev0` in the
  file name).
- **Survives a launcher restart.** Some packages restart the launcher from
  their install script, which used to kill the update half way through. The
  installs now run in a unit of their own.
- **Repairs an interrupted install.** At start, a package that was left half
  set up is finished and the Store's record of it is cleared.

## sudo

0Hero installs packages through the Store's helper, which runs through `sudo`.
The default CardputerZero user has `sudo` without a password. An account you
created or renamed yourself may be asked for one.

From 1.0.2, `zerohero --apply` in a terminal asks for that password (three
tries). It is handed to the installing process through a pipe and never written
to a file, a command line or the environment; `sudo` remembers it for that one
process and is told to forget it when the updates end. The 0Hero app on the
screen cannot ask for a password yet and says so; with
[Ground0](https://github.com/Irak4t0n/Ground0) 0.2.18 or later as the home
screen, updating from its Updates list asks for the password on the device
itself.

If you would rather not be asked at all, you can allow `sudo` without a
password for your account (this lets any program running as you make system
changes without your password, which is how the device ships):

    sudo visudo -f /etc/sudoers.d/010_$USER-nopasswd

Type this one line, replacing `yourname` with your user name, then save
(Ctrl+O, Enter, Ctrl+X in nano):

    yourname ALL=(ALL) NOPASSWD: ALL

`visudo` checks the line before saving. If it complains, press `e` to edit
again; do not force it to save. Check with `sudo -n true`: it should print
nothing.
