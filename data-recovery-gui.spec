# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['packaging/gui_entry.py'],
    pathex=['src'],
    binaries=[],
    datas=[],
    hiddenimports=['data_recovery', 'data_recovery.cli', 'data_recovery.carve', 'data_recovery.contacts', 'data_recovery.record_recovery', 'data_recovery.sqlite_recovery', 'data_recovery.wechat_pc', 'data_recovery.wechat_android', 'data_recovery.wechat_android_crypto', 'data_recovery.wechat_android_forensics', 'data_recovery.backup_extractor', 'data_recovery.gui'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='data-recovery-gui',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
