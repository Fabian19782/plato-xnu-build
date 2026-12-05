#!/usr/bin/env python3
"""Build the minimal Apple Device Tree that the SWEET xnu needs to boot.

Only what the early boot path actually reads (see NOTES.md); every MMIO
address comes from the sweet live FDT. Usage:  mkadt.py OUT.adt [--dump] [--qemu] [--highmem]
"""
import hashlib, os, struct, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import adt  # noqa: E402

# Kernel-managed RAM: above every Qualcomm XPU carve-out (see NOTES.md)
PHYS_BASE = 0xb0000000
MEM_SIZE = 0x4d000000
# Panic log buffer, carved from the TOP of the dram range and exposed to XNU as
# /pram + /chosen/embedded-panic-log-size. Without it, pe_init.c's
# check_for_panic_log() leaves gPanicBase == 0, debug_log_init() bails out twice
# and the kernel hangs right after "kdp_core zlib memory" — reproduced on QEMU
# and independently on ios-fajita.
PANIC_LOG_SIZE = 0x100000
# --highmem (phone only): the whole upper DDR bank. The live FDT memory node is
# <0x80000000 2G>, <0x1_00000000 0xfcc00000>; every fixed reserved-memory
# carve-out is in the low bank and the dynamic pools are limited below 4G.
HIGH_PHYS_BASE = 0x100000000
HIGH_MEM_SIZE = 0xfcc00000
# /arm-io children are relative to this; it must not be 0 (serial_init bails)
SOC_BASE = 0x01000000

GICD, GICD_SIZE = 0x17a00000, 0x10000
GICR, GICR_SIZE = 0x17a60000, 0x100000
FB, FB_SIZE = 0x9c000000, 0x1700000
SWEET_ECID = 0x5357454554000001  # 'SWEET' + 1, synthetic
FB_W, FB_H, FB_STRIDE = 1080, 2400, 1080 * 4
# Internal UFS host (ufshc@1d84000 "ufs_mem"); QEMU virt has none
UFS, UFS_SIZE = 0x01d84000, 0x3000
TIMEBASE = 19200000
VTIMER_INTID = 19
# QEMU virt (-M virt,gic-version=3 -cpu cortex-a76): GICD/GICR and the generic timer's CNTFRQ
QEMU_GICD, QEMU_GICR, QEMU_TIMEBASE = 0x08000000, 0x080a0000, 62500000
QEMU_VTIMER_INTID = 27

BOOT_MANIFEST_HASH = hashlib.sha384(b'sweet boot manifest').digest()

# --plato: Xiaomi 12T (MT6895 / Dimensity 8100). Values from the phone's own
# live FDT, /proc/iomem and dmesg (see the plato-port notes):
#   RAM: iomem "fd280000-23effffff : System RAM" (one contiguous bank).
#   GICv3: DT reg <0x0c000000 0x40000>, <0x0c040000 0x200000>.
#   Timer: 13 MHz, arm,armv8-timer <PPI 11> = INTID 27 (virtual).
#   Framebuffer: LK atag videolfb 0xfd91f000, 1220x2712, pitch 1248 px.
# CPU3 (a Cortex-A55) is kept by the plato shim as the command-mode panel
# refresher (it re-sends the frame every ~33 ms), so the ADT lists cores
# 0-2 (A55) and 4-7 (A78, 2.85 GHz after the shim's cpufreq-hw request).
PLATO = dict(
    phys_base=0x100000000, mem_size=0x100000000,
    gicd=(0x0c000000, 0x40000), gicr=(0x0c040000, 0x200000),
    timebase=13000000, vtimer_intid=27,
    fb=(0xfd91f000, 1248 * 4 * 2720), fb_w=1220, fb_h=2712, fb_stride=1248 * 4,
    ncpus=7, cores=(0, 1, 2, 4, 5, 6, 7), ecid=0x504c41544f000001,  # 'PLATO' + 1, synthetic
)
# PLATO_CORES=4,5,6,7: list only these cores (XNU here treats all cores alike, so threads of
# the CPU renderer often run on the ~3x slower A55s). The FIRST core listed is XNU's boot core
# ("running"): the shim starts XNU there (package.sh passes it as XNU_BOOT_CORE) and turns
# core 0 off when that is not core 0. Core 3 is the shim's panel refresher.
if os.environ.get('PLATO_CORES'):
    PLATO['cores'] = tuple(int(c) for c in os.environ['PLATO_CORES'].split(','))
    PLATO['ncpus'] = len(PLATO['cores'])
    assert 3 not in PLATO['cores'], 'core 3 is the shim refresher'

# The iOS userland is the iPhone X (iPhone10,3 / D22AP) IPSW. MobileGestalt
# derives product type, device class, home-button-less UI, artwork etc. from
# the root identity and /product of the real D22AP device tree. That tree is
# an Apple artifact (kept out of git): extract it from the IPSW with
#   tools/remotezip.py URL DeviceTree.d22ap.im4p DIR
#   ipsw img4 im4p extract DIR/Firmware/all_flash/DeviceTree.d22ap.im4p -o d22ap.adt
D22AP_ADT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '../research/ipsw-x/d22ap.adt')


def d22ap_product(path=D22AP_ADT):
    """/product properties of the real D22AP tree, without the syscfg
    placeholders iBoot would fill in (flag bit set) and the node bookkeeping."""
    if not os.path.exists(path):
        print(f'warning: {path} missing, no /product node', file=sys.stderr)
        return None
    root, _ = adt.parse(open(path, 'rb').read())
    for c in root.children:
        if dict((k, v) for k, f, v in c.props).get('name') == b'product\0':
            return [(k, v) for k, f, v in c.props if not f and k not in ('name', 'AAPL,phandle')]
    raise SystemExit(f'{path}: no /product node')

u32 = lambda *v: struct.pack('<%dI' % len(v), *v)
u64 = lambda *v: struct.pack('<%dQ' % len(v), *v)
cstr = lambda s: s.encode() + b'\0'


def node(name, props=(), children=()):
    n = adt.Node()
    n.props = [('name', 0, cstr(name))] + [(k, 0, v) for k, v in props]
    n.children = list(children)
    return n


def build(seed=None, qemu=False, highmem=False, plato=False):
    """qemu=True: same tree, but with QEMU virt's GIC addresses and CNTFRQ (tools/qemu-sweet.py).
    plato=True: Xiaomi 12T (MT6895) hardware, see PLATO."""
    phys_base, mem_size = (HIGH_PHYS_BASE, HIGH_MEM_SIZE) if highmem else (PHYS_BASE, MEM_SIZE)
    gicd_size, gicr_size = GICD_SIZE, GICR_SIZE
    vtimer_intid = QEMU_VTIMER_INTID if qemu else VTIMER_INTID
    fb, fb_size, fb_w, fb_h, fb_stride = FB, FB_SIZE, FB_W, FB_H, FB_STRIDE
    ncpus, ecid = (1 if qemu else 8), SWEET_ECID
    if plato:
        P = PLATO
        phys_base, mem_size = P['phys_base'], P['mem_size']
        (gicd_p, gicd_size), (gicr_p, gicr_size) = P['gicd'], P['gicr']
        vtimer_intid = P['vtimer_intid']
        fb, fb_size = P['fb']
        fb_w, fb_h, fb_stride = P['fb_w'], P['fb_h'], P['fb_stride']
        ncpus, ecid = P['ncpus'], P['ecid']
    # Carve the panic log off the top so the kernel never allocates over it.
    panic_base = phys_base + mem_size - PANIC_LOG_SIZE
    mem_size -= PANIC_LOG_SIZE
    gicd, gicr, timebase = (QEMU_GICD, QEMU_GICR, QEMU_TIMEBASE) if qemu else (GICD, GICR, TIMEBASE)
    if plato:
        gicd, gicr, timebase = gicd_p, gicr_p, PLATO['timebase']
    seed = seed if seed is not None else os.urandom(64)
    phandle = iter(range(1, 1000))
    ph = lambda: ('AAPL,phandle', u32(next(phandle)))

    chosen = node('chosen', [
        ph(),
        ('dram-base', u64(phys_base)),
        ('dram-size', u64(mem_size)),
        ('random-seed', seed),
        ('debug-enabled', u32(1)),
        ('embedded-panic-log-size', u32(PANIC_LOG_SIZE)),
        ('firmware-version', cstr('sweet-shim')),
        ('system-firmware-version', cstr('sweet-shim')),
        # iBoot's SHA-384 of the boot manifest; /sbin/mount -P 1 exits unless
        # it exists (bind mounts /private/preboot/<hex>/usr/standalone/firmware,
        # tolerating a missing directory). Fixed stand-in value.
        ('boot-manifest-hash', BOOT_MANIFEST_HASH),
        # libimg4 (cryptexd) aborts "failed to get crypto algorithm" without
        # it; real A11+ device trees say sha2-384.
        ('crypto-hash-method', cstr('sha2-384')),
        # MobileGestalt's screen class: display-scale (u32, default 0) comes
        # from /chosen, the pixel size from IOMobileFramebuffer. Scale 0 makes
        # SpringBoard's FBSDisplayMode "infxinf@0x" invalid. 1080x2400 @3x =
        # 360x800 points (like iPhone X class devices).
        # PLATO_SCALE=2 PLATO_POINTS=414x896: iOS draws at 2x like an iPhone XR (828x1792);
        # 375x812@2x has no status bar provider (red rdar:45025538 bar). The plato kernel
        # (kpatch.py --scale2) presents 828x1792 and stretches it to the panel.
        ('display-scale', u32(int(os.environ.get('PLATO_SCALE', '3')))),
        # XNU derives IOPlatformUUID (gethostuuid) from these on arm; without
        # them CFPreferences cannot use kCFPreferencesCurrentHost (no ByHost
        # files), so e.g. DataMigration never records LastSystemVersion and
        # migrates on every boot. Synthetic ECID (not the phone's); chip-id
        # of the A11 that the iPhone X userland expects.
        ('unique-chip-id', struct.pack('<Q', ecid)),
        ('chip-id', u32(0x8015)),
        # Security status as on a dev-fused, undemoted board (tuple 0,0,1,1):
        # MobileGestalt reads these from /chosen, and mobileactivationd's
        # DeviceType then takes its native "Hactivation" branch (state
        # Activated without an activation record; no SEP, no baseband here).
        ('certificate-production-status', u32(0)),
        ('effective-production-status-ap', u32(0)),
        ('certificate-security-mode', u32(1)),
        ('effective-security-mode-sep', u32(1)),
    ], [node('memory-map', [ph()]),
        # Local boot policy (kern_csr.c): SIP relaxed like `csrutil disable`
        # (lp-sip0: untrusted kexts, unrestricted FS, task_for_pid, kernel
        # debugger, dtrace, nvram), lp-sip1: unauthenticated (unsealed) root.
        # The iOS shared cache is in no trust cache, so dyld can only map it
        # with CSR_ALLOW_UNRESTRICTED_FS (vm_unix.c shared region checks).
        node('asmb', [ph(), ('lp-sip0', u64(0x6f)), ('lp-sip1', u32(1))])])

    # SWEET SMP: all eight cores in physical-core order (0-5 Cortex-A55,
    # 6-7 Cortex-A76), one homogeneous cluster. The kernel defaults to one
    # and uses cpus=N to select an initial prefix (N <= 8).
    # QEMU retains its original single-CPU tree: its MPIDRs differ from sweet.
    cpu_nodes = []
    cores = PLATO['cores'] if plato else tuple(range(ncpus))
    for idx, core in enumerate(cores):
        cpu_nodes.append(node(f'cpu{idx}', [
            ph(),
            ('device_type', cstr('cpu')),
            # SweetCPU matches IONameMatch 'qcom,kryo470' (KernelConfigTables.cpp); keep it first on plato too.
            ('compatible', cstr('qcom,kryo470') + (cstr('arm,cortex-a55') if plato else b'') + cstr('ARM,v8')),
            ('reg', u32(core << 8)),  # actual MPIDR Aff1:Aff0, NOT logical ID
            ('cpu-id', u32(idx)),    # descriptive: XNU assigns IDs by DT order
            ('cluster-id', u32(0)),  # descriptive; see ml_parse_cpu_topology
            ('cluster-type', u32(0)),  # homogeneous CLUSTER_TYPE_SMP, not AMP
            ('die-cluster-id', u32(0)),
            ('cluster-core-id', u32(core)),
            ('l2-cache-id', u32(core)),  # distinct per-core L2 nodes in live FDT
            ('l3-cache-id', u32(0)),     # shared L3
            ('state', cstr('running' if idx == 0 else 'stopped')),
            ('timebase-frequency', u32(timebase)),
            ('clock-frequency', u32(2304000000 if core >= 6 else 1804800000)),
            ('bus-frequency', u32(100000000)),
            ('memory-frequency', u32(1866000000)),
            ('peripheral-frequency', u32(timebase)),
            ('fixed-frequency', u32(timebase)),
        ]))
    cpus = node('cpus', [ph(), ('#address-cells', u32(1)),
                         ('#size-cells', u32(0))], cpu_nodes)

    gic = node('gic', [
        ph(),
        ('compatible', cstr('arm,gic-v3')),
        ('interrupt-controller', b''),
        ('virtual-timer-intid', u32(vtimer_intid)),
        ('reg', u64(gicd - SOC_BASE, gicd_size, gicr - SOC_BASE, gicr_size)),
    ])
    arm_io = node('arm-io', [
        ph(),
        ('device_type', cstr('sweet-io')),
        ('compatible', cstr('sweet-io') + cstr('arm-io')),
        ('#address-cells', u32(2)),
        ('#size-cells', u32(2)),
        ('ranges', u64(0, SOC_BASE, 0x100000000 - SOC_BASE)),
    ], [gic,
        # No hardware: watchdogd checks IODeviceTree:/arm-io/wdt for no-pmu and
        # otherwise crashes trying to set the PMU boot stage (customer builds
        # ignore the -wdt_no_pmu boot-arg).
        node('wdt', [ph(), ('no-pmu', u32(1))]),
        # Main display: IOMobileFramebuffer.framework counts /arm-io children
        # with this device_type and reads the canvas size from the node
        # (the presented iPhone X size, see SweetFramebuffer.cpp);
        # the kernel's AppleCLCD matches the compatible string.
        node('disp0', [
            ph(),
            ('device_type', cstr('display-subsystem')),
            ('compatible', cstr('sweet,display')),
            ('canvas-width', u32(int(os.environ.get('PLATO_POINTS', '375x812').split('x')[0]) * int(os.environ.get('PLATO_SCALE', '3')))),
            ('canvas-height', u32(int(os.environ.get('PLATO_POINTS', '375x812').split('x')[1]) * int(os.environ.get('PLATO_SCALE', '3')))),
        ])])

    fbcon = node('sweet-fbcon', [
        ph(),
        ('reg', u64(fb, fb_size)),
        ('width', u32(fb_w)),
        ('height', u32(fb_h)),
        ('stride', u32(fb_stride)),
    ])

    # bsd/dev/sweet_ufs.c: the UFS host ABL leaves running (absolute physical reg).
    # plato: MT6895 UFSHCI, iomem "112b0000-112b22ff : ufshci@112b0000"; the
    # driver only uses standard UFSHCI registers and LK's running link.
    ufs = node('sweet-ufs', [
        ph(),
        ('compatible', cstr('mediatek,mt8183-ufshci') if plato else cstr('qcom,ufshc')),
        ('reg', u64(0x112b0000, 0x2300) if plato else u64(UFS, UFS_SIZE)),
    ])

    # pmap_compute_max_asids requires the node even when no overrides are set.
    # An absent pmap-max-asids property selects XNU's own MAX_ASIDS default.
    # No effaceable storage: keybagd then reads /private/var/keybags/systembag.kb
    # as a plain plist instead of decrypting it with the effaceable key.
    defaults = node('defaults', [ph(), ('no-effaceable-storage', u32(1))])

    # MobileGestalt HomeButtonType = IODeviceTree:/buttons home-button-type
    # (D22AP: 2, no Home button; absent = 0 = Home-button device).
    buttons = node('buttons', [
        ph(),
        ('button-names', cstr('volup') + cstr('voldown') + cstr('hold')),
        ('home-button-type', u32(2)),
        ('opposed-power-vol-buttons', u32(1)),
    ])

    product_props = d22ap_product()
    if product_props and plato:
        # The iPhone X tree says artwork-display-gamut P3, so MobileGestalt/UIKit
        # ask for wide colour: SpringBoard snapshots in 'w30r' (10-bit),
        # backdrops in 'b3a8' (10-bit + alpha plane), half-float 'RGhA'. CPU
        # rendering of those gave black app launches and flashing materials.
        # Declare an sRGB panel: plain 8-bit BGRA everywhere.
        product_props = [(k, cstr('sRGB') if k == 'artwork-display-gamut' else v)
                         for k, v in product_props]
        # MobileGestalt DeviceSupportsASTC (key ji56BO1mUeT7Qg9RO7Er9w) = feature
        # set class or fallbacks contain APPLE2 / MTL2,2. With it, SpringBoard,
        # SplashBoard, PaperBoardUI, CoreUI and ImageIO store images as ASTC
        # GPU textures, which the CPU renderer draws magenta/black (wallpaper,
        # app launch snapshots). Drop APPLE2 from the fallbacks.
        def no_apple2(v):
            parts = v.rstrip(b'\0').split(b':')
            return b':'.join(p for p in parts if p not in (b'APPLE2', b'MTL2,2')) + b'\0'
        product_props = [(k, no_apple2(v) if k == 'graphics-featureset-fallbacks' else v)
                         for k, v in product_props]
        # PLATO_SCALE=2 PLATO_POINTS=414x896: identify the screen like an iPhone XR, else UIKit
        # keeps picking iPhone X (2436 @3x) assets and status bar and shows the red
        # rdar:45025538 bar: artwork-device-subtype 1792, artwork-scale-factor 2.
        if os.environ.get('PLATO_SCALE') == '2':
            sub = int(os.environ.get('PLATO_POINTS', '375x812').split('x')[1]) * 2
            product_props = [(k, u32(sub) if k == 'artwork-device-subtype' else
                              u32(2) if k == 'artwork-scale-factor' else v)
                             for k, v in product_props]
    product = [node('product', [ph()] + product_props)] if product_props else []

    # Panic log region. /pram reg = <phys size>; it sits just above the
    # dram-size we expose, so XNU maps it but never allocates into it.
    pram = node('pram', [ph(), ('reg', u64(panic_base) + u64(PANIC_LOG_SIZE))])

    # Identity of the iPhone X whose userland runs here: compatible[0] is
    # hw.model/hw.target (D22AP), model is hw.machine/hw.product
    # (iPhone10,3). 'xiaomi,sweet' stays for SweetPlatformExpert matching.
    return node('device-tree', [
        ph(),
        ('compatible', cstr('D22AP') + cstr('iPhone10,3') + cstr('xiaomi,sweet') + cstr('qcom,sm7150') + cstr('AppleARM')),
        ('model', cstr('iPhone10,3')),
        ('target-type', cstr('D22')),
        ('target-sub-type', cstr('D22AP')),
        ('manufacturer', cstr('Apple Inc.')),
        ('#address-cells', u32(2)),
        ('#size-cells', u32(2)),
    ], [chosen, defaults, cpus, arm_io, fbcon, buttons, pram] + product + ([] if qemu else [ufs]))


if __name__ == '__main__':
    root = build(qemu='--qemu' in sys.argv, highmem='--highmem' in sys.argv, plato='--plato' in sys.argv)
    blob = adt.serialize(root)
    open(sys.argv[1], 'wb').write(blob)
    if '--dump' in sys.argv:
        adt.dump(adt.parse(blob)[0])
    print(f'{sys.argv[1]}: {len(blob)} bytes', file=sys.stderr)
