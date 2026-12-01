# Artificer

An [Anvil](https://github.com/happy-dwarf-team/anvil) plugin that keeps Europa Universalis IV
fast in long sessions.

EU4 keeps parts of its interface after it is done with them: it hides them, and every
frame still walks through all the hidden ones. After a few hours there are tens of
thousands, the game uses more memory and runs slower even while paused, and only a restart
clears them. Artificer deletes two kinds:

- message pop-ups you closed (4,637 after about 2.5 hours in one test), a few seconds
  after they close;
- the province view's modifier icons (68,829 after 3 hours of play in another), as soon as
  the view stops showing them.

## Requirements

- EU4 1.37.5, Steam, Windows 64-bit. On any other build, Anvil skips the plugin and the
  game starts as usual.
- [Anvil](https://anvil.happydwarf.dev/) 1.x (plugin API 2) installed in the game folder.

## Install

Download `artificer-<version>.zip` from the
[latest release](https://github.com/mosharky/Artificer/releases/latest) and unpack it into
`<EU4>/anvil/plugins/`. Start the game; `<EU4>/anvil/anvil.log` should show
`artificer ... loaded`.

## Settings

| Setting | Default | What it does |
| --- | --- | --- |
| Delete closed message pop-ups | on | Deletes closed message pop-ups. Applies at once. |
| Delete stale province modifier icons | on | Deletes the modifier icons the province view no longer shows. Applies at once. |

Change them in the Anvil overlay (Ctrl+Shift+F12) or in Anvil Manager.

Artificer changes no game files and does not affect gameplay, so the checksum stays the
same and ironman achievements stay available.

## Build

You need Visual Studio 2022 or newer with **Desktop development with C++**. From a
Developer PowerShell for VS:

```powershell
cmake --preset x64-release
cmake --build --preset x64-release
```

The first configure downloads the Anvil SDK. The plugin lands in
`out/build/x64-release/plugin/artificer/`; copy that folder to `<EU4>/anvil/plugins/`
with the game closed.

After changing `symbols.toml`, configure with `-DEU4_EXE=<path to eu4.exe>`, build the
`artificer-check` target, and commit the new `symbols.lock`.

## More

- [docs/popup-leak.md](docs/popup-leak.md) and
  [docs/modifier-icon-leak.md](docs/modifier-icon-leak.md): how the leaks work, with the
  game addresses.
- [CONTRIBUTING.md](CONTRIBUTING.md): pull requests, commit titles and releases.

## License

[MIT](LICENSE). Artificer is an unofficial community project, not affiliated with or
endorsed by Paradox Interactive.
