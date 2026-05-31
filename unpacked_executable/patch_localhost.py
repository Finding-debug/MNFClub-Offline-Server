#!/usr/bin/env python3

import struct
import zlib

EXE_IN  = 'MNF Club.exe'
EXE_OUT = 'MNF Club_localhost.exe'

# ── Load exe ──────────────────────────────────────────────────────────────────
print(f'Reading {EXE_IN} ...')
with open(EXE_IN, 'rb') as f:
    exe = bytearray(f.read())
print(f'  Size: {len(exe):,} bytes')

# ── Find the target SWF (compressed, containing our URLs) ────────────────────
SWF_OFFSET      = None
compressed_size = None
decompressed    = None
swf_version     = None
orig_uncmp      = None

search_from = 0
while True:
    idx = exe.find(b'CWS', search_from)
    if idx == -1:
        break
    ver   = exe[idx + 3]
    uncmp = struct.unpack_from('<I', exe, idx + 4)[0]
    if 1 <= ver <= 50 and 1_000 < uncmp < 100_000_000:
        try:
            d   = zlib.decompressobj()
            out = d.decompress(bytes(exe[idx + 8:]))
            if b'212.8.253.114' in out or b'mnfclub.com' in out:
                SWF_OFFSET      = idx
                compressed_size = len(bytes(exe[idx + 8:])) - len(d.unused_data)
                decompressed    = bytearray(out)
                swf_version     = ver
                orig_uncmp      = uncmp
                break
        except zlib.error:
            pass
    search_from = idx + 1

if SWF_OFFSET is None:
    raise RuntimeError('Could not find the embedded SWF containing server URLs.')

BLOCK_SIZE = 8 + compressed_size

print(f'Found SWF at offset {hex(SWF_OFFSET)}:')
print(f'  Flash version     : {swf_version}')
print(f'  Compressed size   : {compressed_size:,} bytes')
print(f'  Uncompressed size : {len(decompressed):,} bytes')
print(f'  Block in file     : {BLOCK_SIZE:,} bytes (will be preserved exactly)')

# ── Replace URL strings with same-length loopback IP replacements ─────────────
# CRITICAL: These strings live inside an AS2 ConstantPool (action 0x88).
# The pool stores an explicit data_len covering all string bytes including
# their null terminators.  Each string occupies exactly (len + 1) bytes in the
# pool: the chars followed by \x00.
#
# The replacement strings are chosen so their byte length is IDENTICAL to the
# original, using loopback IPs from the 127.0.0.0/8 block:
#
#   IP lengths used:
#     127.127.127.1   = 13 chars  →  http:// (7) + 13 = 20,  https:// (8) + 13 = 21
#     127.255.255.255 = 15 chars  →  http:// (7) + 15 = 22,  https:// (8) + 15 = 23
#
# All 127.x.x.x addresses are loopback on Windows (127.0.0.0/8 block).
# The server binds to 0.0.0.0 so it accepts connections on all of them.
# No padding characters are needed, so the SharedObject .sol path is a clean
# Windows-compatible directory structure.

# Each tuple: (original_bytes, replacement_bytes) — lengths MUST be equal.
replacements = [
    (b'http://212.8.253.114',    b'http://127.000.000.1'),    # 20 B → 20 B
    (b'https://212.8.253.114',   b'https://127.000.000.1'),   # 21 B → 21 B
    (b'http://www.mnfclub.com',  b'http://127.000.000.001'),  # 22 B → 22 B
    (b'https://www.mnfclub.com', b'https://127.000.000.001'), # 23 B → 23 B
]

# Sanity-check lengths before touching anything.
for old, new in replacements:
    assert len(old) == len(new), (
        f'BUG: length mismatch — {old!r} ({len(old)}B) vs {new!r} ({len(new)}B)'
    )
    assert b'\x00' not in new, f'BUG: null byte in replacement {new!r}'

total_replaced = 0
for old, new in replacements:
    start = 0
    while True:
        pos = decompressed.find(old, start)
        if pos == -1:
            break
        print(f'  [{total_replaced + 1}] offset {pos}: {old} → {new}')
        decompressed[pos:pos + len(old)] = new
        start = pos + len(new)
        total_replaced += 1

if total_replaced == 0:
    raise RuntimeError('No URL strings replaced — check search patterns.')
print(f'Replaced {total_replaced} occurrence(s).')
print(f'Decompressed size unchanged: {len(decompressed):,} bytes')

# ── Recompress ────────────────────────────────────────────────────────────────
new_cmp = zlib.compress(bytes(decompressed), level=9)
print(f'Recompressed: {len(new_cmp):,} bytes (original: {compressed_size:,})')

if len(new_cmp) > compressed_size:
    new_cmp = zlib.compress(bytes(decompressed), level=1)
    print(f'Retried at level=1: {len(new_cmp):,} bytes')
    if len(new_cmp) > compressed_size:
        raise RuntimeError(
            f'New compressed SWF ({len(new_cmp):,}) exceeds original block '
            f'({compressed_size:,}) — in-place patch not possible.'
        )

# ── Build new SWF block, padded to exactly BLOCK_SIZE bytes ──────────────────
padding = b'\x00' * (BLOCK_SIZE - 8 - len(new_cmp))
new_swf = b'CWS' + bytes([swf_version]) + struct.pack('<I', orig_uncmp) + new_cmp + padding
assert len(new_swf) == BLOCK_SIZE, f'BUG: {len(new_swf)} != {BLOCK_SIZE}'

# ── Patch in-place ────────────────────────────────────────────────────────────
exe[SWF_OFFSET:SWF_OFFSET + BLOCK_SIZE] = new_swf
print(f'SWF block patched in-place — {len(padding):,} bytes of null padding added.')

# ── Clear PE checksum ─────────────────────────────────────────────────────────
pe_off     = struct.unpack_from('<I', exe, 0x3c)[0]
chksum_off = pe_off + 24 + 64
struct.pack_into('<I', exe, chksum_off, 0)
print('PE checksum zeroed.')

# ── Clear Authenticode security directory entry ───────────────────────────────
opt_mag = struct.unpack_from('<H', exe, pe_off + 24)[0]
if opt_mag == 0x10b:        # PE32
    sec_dir_off = pe_off + 24 + 128
elif opt_mag == 0x20b:      # PE32+
    sec_dir_off = pe_off + 24 + 144
else:
    sec_dir_off = None
    print(f'WARNING: unknown optional-header magic {hex(opt_mag)} — skipping security dir.')

if sec_dir_off:
    sec_va, sec_sz = struct.unpack_from('<II', exe, sec_dir_off)
    if sec_sz:
        struct.pack_into('<II', exe, sec_dir_off, 0, 0)
        print(f'Authenticode directory entry cleared (was VA={hex(sec_va)} size={sec_sz}).')
    else:
        print('No Authenticode signature found (already unsigned).')

# ── Write output ──────────────────────────────────────────────────────────────
with open(EXE_OUT, 'wb') as f:
    f.write(bytes(exe))

print(f'\nDone. Written: {EXE_OUT}')
print(f'  File size: {len(exe):,} bytes (unchanged from original)')
print()
print('SharedObject save files will be stored under:')
print('  …\\#SharedObjects\\<token>\\13.60.202.251\\swf2\\<screen>.swf\\userData.sol')
print('  …\\#SharedObjects\\<token>\\13.60.202.251\\swf2\\<screen>.swf\\userData.sol')
