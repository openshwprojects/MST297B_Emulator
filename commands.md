# U-Boot command reference — Manta DVB-T2 (MStar MST297B / board K5AP)

Commands accepted by the MBoot / U-Boot 2011.06 shell in
`Manta_DVBT2_DVBT018.bin` (build `MBOT-1106.0.10.936a0fd.201806111716`).

**68 commands.**

## Where this list comes from

`help` is *not* registered in this build, so the shell cannot list its own
commands — typing `help` just returns `Unknown command 'help' - try 'help'`.
The list was instead recovered from U-Boot's `cmd_tbl_t` linker table in
memory, which is the authoritative source:

```c
struct cmd_tbl_s {
    char *name; int maxargs; int repeatable;
    int (*cmd)(...); char *usage; char *help;
};
```

Regenerate at any time with:

```bash
python mst297b_emu.py 75 -hitkey -cmdlist
```

To try commands interactively (`run_console.bat`), reach the `k5ap#` prompt by
pressing **Enter** at the autoboot prompt — Enter (CR, 0x0D) is the only key
MStar's `abortboot` acts on; space, ESC and Ctrl-C are read and ignored.

## Commands by area

### Boot and execution
| Command | Notes |
| --- | --- |
| `bootm` | boot an image from memory |
| `go` | jump to an address — used by `bootcmd` as `go 0x80000224` |
| `bootcheck` | |
| `bootargs_set` | |
| `read_boot_info` | reads the boot-info block; logs `AppMagicFlag` errors |
| `LzmaDec` | LZMA decompress — `LzmaDec <src> <len> <dst> <workspace>` |
| `mscompress7` | |
| `delay` | |
| `gettime` | prints `[executeTime:N] [currentTime:N]` |
| `reset` | **reboots the board** |
| `exit` | |

### Environment
| Command | Notes |
| --- | --- |
| `printenv` | *print environment variables* (usage string present in table) |
| `setenv` | *set environment variables* (usage string present in table) |
| `saveenv` | **writes flash** |
| `loadenv` / `envload` | |
| `cleanallenv` | **erases the environment** |
| `default` | **restores defaults** |
| `save` | **writes flash** |
| `set` / `print` / `showvar` / `delete` | |

### SPI flash and low-level I/O
| Command | Notes |
| --- | --- |
| `spi_rdc` | read flash → memory — `spi_rdc <dst> <offset> <size>` |
| `spi_wrc` | **writes flash** |
| `spi` | |
| `spi2usb` | |
| `updatemiureg` | DRAM controller registers |
| `init_raw_io` / `config_raw_io` | |

### USB and filesystem
`usb` · `usb_bin_check` · `fatload` · `fatls` · `fatwrite` · `fatfilesize`
`fatpartload` · `filepartload` · `filepartloadSeg` · `du`

### Upgrade / OTA (MStar-specific)
`ustar` · `austar` · `custar` · `bootupgrade_init` · `bootupgrade_clean`
`ota_zip_check` · `update_mode` · `force_overwrite` · `force_overwrite_init`
`dont_overwrite` · `dont_overwrite_init` · `dont_overwrite_free`

These drive firmware updates and **write flash** — `dont_overwrite` appears in
the normal boot log as `enable dont overwrite function`.

### Display and boot logo
`bootlogo_lite` · `draw_progress` · `draw_rect` · `osd_flush`

### Version, identity, test
| Command | Observed output |
| --- | --- |
| `mversion` | `Changelist: 00112233` |
| `showversion` | `MstarCore/MstarApp/MstarCustomer/Tool/Uboot/Sboot:936a0fd` |
| `checkVersion` | |
| `cusid` | |
| `checktee` | secure-world check; boot log reports `Security=Non-TEE` |
| `unlockcmi` | |
| `pcietest` | |
| `CmdPerformanceTest` | |
| `test` · `true` · `false` · `fi` | shell scripting primitives |

## How the list was verified

A pattern scan can throw false positives, so the table was checked against the
running shell — recovered names work, invented ones do not:

```
k5ap# mversion        -> Changelist:  00112233
k5ap# showversion     -> MstarCore:936a0fd ...
k5ap# gettime         -> [executeTime:0] [currentTime:0]
k5ap# true            -> (silent, as expected)
k5ap# zzznotacommand  -> Unknown command 'zzznotacommand' - try 'help'
k5ap# foobar123       -> Unknown command 'foobar123' - try 'help'
```

`showversion` reporting `936a0fd` matches the build hash in the U-Boot banner,
which independently corroborates that the table is real.

## Caveats

* **Only `printenv` and `setenv` carry usage strings** in this build's table;
  every other entry has an empty usage field. Argument syntax for the rest
  would need each handler disassembled, so the notes above come from observed
  output and from `bootcmd`, not from the firmware's own documentation.
* **Commands marked "writes flash" or "reboots" will end an emulation session**
  and are best avoided while exploring: `reset`, `saveenv`, `save`,
  `cleanallenv`, `default`, `spi_wrc`, and the `*star` / upgrade family.
* The full alphabetical list, if you want it in one block:

```
CmdPerformanceTest  LzmaDec        austar              bootargs_set
bootcheck           bootlogo_lite  bootm               bootupgrade_clean
bootupgrade_init    checkVersion   checktee            cleanallenv
config_raw_io       cusid          custar              default
delay               delete         dont_overwrite      dont_overwrite_free
dont_overwrite_init draw_progress  draw_rect           du
envload             exit           false               fatfilesize
fatload             fatls          fatpartload         fatwrite
fi                  filepartload   filepartloadSeg     force_overwrite
force_overwrite_init gettime       go                  init_raw_io
loadenv             mscompress7    mversion            osd_flush
ota_zip_check       pcietest       print               printenv
read_boot_info      reset          save                saveenv
set                 setenv         showvar             showversion
spi                 spi2usb        spi_rdc             spi_wrc
test                true           unlockcmi           update_mode
updatemiureg        usb            usb_bin_check       ustar
```
