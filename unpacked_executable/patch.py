#!/usr/bin/env python3
"""
MNF Club.exe patcher - redirects server connections to 13.60.202.251

All replacements are exact same-length byte substitutions, so no SWF
structural fields (ConstantPool data_len, DoAction RECORDHEADER, CWS
fileLength) ever need to be updated.  The recompressed block fits inside
the original file slot with zero structural risk.

URL inventory found in the embedded SWF
----------------------------------------
  http://212.8.253.114   (20 B)  -- actual game server connections
  https://212.8.253.114  (21 B)  -- actual game server connections (HTTPS)
  http://www.mnfclub.com  (22 B) -- System.security.allowDomain() call only
  https://www.mnfclub.com (23 B) -- System.security.allowDomain() call only

Replacement strategy
--------------------
  212.8.253.114  (13 chars) -> 13.60.202.251  (13 chars)  exact length
  www.mnfclub.com (15 chars) -> 127.255.255.255 (15 chars) exact length

The mnfclub.com URLs are used exclusively for System.security.allowDomain(),
which controls cross-domain SWF access -- it does NOT make a network
connection.  Replacing it with the broadcast/loopback address 127.255.255.255
is functionally neutral: the Flash runtime will call allowDomain on that
string and move on.  The actual server TCP connections all go through the
212.8.253.114 URLs, which we redirect to 13.60.202.251.
"""

import struct
import zlib

EXE_IN  = 'MNF Club.exe'
EXE_OUT = 'MNF Club_patched.exe'

TARGET_IP        = '13.60.202.251'    # real remote game server
ALLOW_DOMAIN_IP  = '127.255.255.255'  # neutral placeholder for allowDomain()

# All pairs are guaranteed same-length (asserted below).
SIMPLE_REPLACEMENTS = [
    # Game server connections
    (b'http://212.8.253.114',    b'http://13.60.202.251'),    # 20 B -> 20 B
    (b'https://212.8.253.114',   b'https://13.60.202.251'),   # 21 B -> 21 B
    # allowDomain-only URLs -- kept same length via a loopback placeholder
    (b'http://www.mnfclub.com',  b'http://127.255.255.255'),  # 22 B -> 22 B
    (b'https://www.mnfclub.com', b'https://127.255.255.255'), # 23 B -> 23 B
]

# Sanity-check: every pair must be exactly the same length.
for _old, _new in SIMPLE_REPLACEMENTS:
    assert len(_old) == len(_new), (
        f'BUG: length mismatch: {_old!r} ({len(_old)} B) vs {_new!r} ({len(_new)} B)'
    )
    assert b'\x00' not in _new, f'BUG: null byte in replacement {_new!r}'


# -- Load exe ------------------------------------------------------------------
print(f'Reading {EXE_IN} ...')
with open(EXE_IN, 'rb') as f:
    exe = bytearray(f.read())
print(f'  Size: {len(exe):,} bytes')


# -- Find the embedded SWF that contains the target URLs ----------------------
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

print(f'\nFound SWF at offset {hex(SWF_OFFSET)}:')
print(f'  Flash version     : {swf_version}')
print(f'  Compressed size   : {compressed_size:,} bytes')
print(f'  Uncompressed size : {len(decompressed):,} bytes')
print(f'  Block in file     : {BLOCK_SIZE:,} bytes (will be preserved exactly)')


# -- Same-length byte patches -------------------------------------------------
print('\nApplying same-length URL patches ...')
total_replaced = 0
for old, new in SIMPLE_REPLACEMENTS:
    start = 0
    count = 0
    while True:
        pos = decompressed.find(old, start)
        if pos == -1:
            break
        print(f'  offset {pos:#010x}: {old.decode()} -> {new.decode()}')
        decompressed[pos:pos + len(old)] = new
        start = pos + len(new)
        count += 1
    if count:
        print(f'    {count} replacement(s)')
    total_replaced += count

if total_replaced == 0:
    raise RuntimeError('No URL strings replaced - already patched or wrong exe?')

print(f'\nTotal replacements : {total_replaced}')
print(f'Decompressed size  : {len(decompressed):,} bytes (unchanged)')


# -- Recompress ---------------------------------------------------------------
new_cmp = zlib.compress(bytes(decompressed), level=9)
print(f'\nRecompressed: {len(new_cmp):,} bytes (original slot: {compressed_size:,} bytes)')

if len(new_cmp) > compressed_size:
    new_cmp = zlib.compress(bytes(decompressed), level=1)
    print(f'Retried at level=1: {len(new_cmp):,} bytes')
    if len(new_cmp) > compressed_size:
        raise RuntimeError(
            f'Recompressed SWF ({len(new_cmp):,} B) exceeds original block '
            f'({compressed_size:,} B) - in-place patch not possible.'
        )


# -- Build new SWF block, padded to exactly BLOCK_SIZE bytes ------------------
# orig_uncmp (fileLength) records 8 + decompressed size and is unchanged
# because same-length replacement keeps the decompressed body the same size.
padding = b'\x00' * (BLOCK_SIZE - 8 - len(new_cmp))
new_swf = (b'CWS' + bytes([swf_version])
           + struct.pack('<I', orig_uncmp)
           + new_cmp + padding)
assert len(new_swf) == BLOCK_SIZE, f'BUG: {len(new_swf)} != {BLOCK_SIZE}'


# -- Patch in-place -----------------------------------------------------------
exe[SWF_OFFSET:SWF_OFFSET + BLOCK_SIZE] = new_swf
print(f'SWF block patched - {len(padding):,} bytes of null padding added.')


# -- Clear PE checksum --------------------------------------------------------
pe_off     = struct.unpack_from('<I', exe, 0x3c)[0]
chksum_off = pe_off + 24 + 64
struct.pack_into('<I', exe, chksum_off, 0)
print('PE checksum zeroed.')


# -- Clear Authenticode security directory entry ------------------------------
opt_mag = struct.unpack_from('<H', exe, pe_off + 24)[0]
if opt_mag == 0x10b:
    sec_dir_off = pe_off + 24 + 128
elif opt_mag == 0x20b:
    sec_dir_off = pe_off + 24 + 144
else:
    sec_dir_off = None
    print(f'WARNING: unknown optional-header magic {hex(opt_mag)} - skipping security dir.')

if sec_dir_off:
    sec_va, sec_sz = struct.unpack_from('<II', exe, sec_dir_off)
    if sec_sz:
        struct.pack_into('<II', exe, sec_dir_off, 0, 0)
        print(f'Authenticode directory cleared (was VA={hex(sec_va)} size={sec_sz}).')
    else:
        print('No Authenticode signature (already unsigned).')


# -- Write output -------------------------------------------------------------
with open(EXE_OUT, 'wb') as f:
    f.write(bytes(exe))

print(f'\nDone. Written: {EXE_OUT}')
print(f'  File size: {len(exe):,} bytes (unchanged from original)')
print()
print(f'Game server connections now point to : {TARGET_IP}')
print(f'allowDomain() placeholder            : {ALLOW_DOMAIN_IP} (loopback, harmless)')
print('SharedObject save files will be stored under:')
print(f'  ...\\#SharedObjects\\<token>\\{TARGET_IP}\\swf2\\<screen>.swf\\userData.sol')
