"""Vectorised Q6_K quantizer (port of ggml quantize_row_q6_K_ref + make_qx_quants rmse_type=1).

Layout per block of 256 values (210 bytes): ql[128] | qh[64] | scales[16] | d(f16)[2]
"""
import numpy as np

QK_K = 256
GROUP_MAX_EPS = 1e-8


def make_qx16(x):
    """x: (M, 16) float32. Returns (scale (M,), L (M,16) int32 in [-32,31])."""
    M = x.shape[0]
    ax = np.abs(x)
    amax = ax.max(axis=1)
    maxv = np.take_along_axis(x, ax.argmax(axis=1)[:, None], axis=1)[:, 0]
    zero = amax < GROUP_MAX_EPS
    safe_max = np.where(zero, np.float32(1.0), maxv)
    w = x * x
    Lbest = np.zeros((M, 16), dtype=np.int8)
    scale_best = np.zeros(M, dtype=np.float32)

    def trial(iscale):
        l = np.rint(iscale[:, None] * x)
        l = np.clip(l, -32, 31)
        sumlx = (w * x * l).sum(axis=1)
        suml2 = (w * l * l).sum(axis=1)
        return l, sumlx, suml2

    l0, sumlx, suml2 = trial(-32.0 / safe_max)
    sc = np.where(suml2 > 0, sumlx / np.where(suml2 > 0, suml2, 1.0), 0.0).astype(np.float32)
    best = sc * sumlx
    Lbest = np.where(zero[:, None], 0, l0).astype(np.int8)
    scale_best = np.where(zero, 0, sc).astype(np.float32)
    bestv = np.where(zero, 0, best).astype(np.float32)
    for is_ in range(-9, 10):
        if is_ == 0:
            continue
        iscale = -(32.0 + 0.1 * is_) / safe_max
        l, sumlx, suml2 = trial(iscale)
        better = (~zero) & (suml2 > 0) & (sumlx * sumlx > bestv * suml2)
        if better.any():
            sc_new = (sumlx / np.where(suml2 > 0, suml2, 1.0)).astype(np.float32)
            Lbest = np.where(better[:, None], l, Lbest).astype(np.int8)
            scale_best = np.where(better, sc_new, scale_best)
            bestv = np.where(better, sc_new * sumlx, bestv)
    return scale_best, Lbest


def quantize_q6_k(x):
    """x: (nb, 256) float32 -> bytes (nb*210,) uint8 (block_q6_K array)."""
    x = np.ascontiguousarray(x, dtype=np.float32)
    nb = x.shape[0]
    sub = x.reshape(nb * 16, 16)
    scale_sub, Lsub = make_qx16(sub)
    scale_sub = scale_sub.reshape(nb, 16)

    abs_sc = np.abs(scale_sub)
    am = abs_sc.max(axis=1)
    zero_block = am < GROUP_MAX_EPS
    idx = abs_sc.argmax(axis=1)
    max_scale = scale_sub[np.arange(nb), idx]
    safe_ms = np.where(zero_block, np.float32(1.0), max_scale)
    iscale = -128.0 / safe_ms
    d32 = np.where(zero_block, 0.0, 1.0 / np.where(zero_block, 1.0, iscale)).astype(np.float32)
    d16 = d32.astype(np.float16)
    dused = d16.astype(np.float32)
    sc_i = np.where(zero_block[:, None], 0,
                    np.clip(np.rint(iscale[:, None] * scale_sub), -128, 127)).astype(np.int8)

    # quantized values per sub-block using dequantised scales
    xg = x.reshape(nb, 16, 16)
    dval = dused[:, None] * sc_i.astype(np.float32)
    nz = dval != 0
    with np.errstate(divide="ignore", invalid="ignore"):
        l = np.rint(xg / dval[:, :, None])
    l = np.where(nz[:, :, None], np.clip(l, -32, 31), 0).astype(np.int32) + 32
    L = l.reshape(nb, 256).astype(np.uint8)

    # packing
    ql = np.empty((nb, 128), dtype=np.uint8)
    qh = np.empty((nb, 64), dtype=np.uint8)
    for ci, j in enumerate((0, 128)):
        q1 = L[:, j + 0: j + 32].astype(np.uint8)
        q2 = L[:, j + 32: j + 64].astype(np.uint8)
        q3 = L[:, j + 64: j + 96].astype(np.uint8)
        q4 = L[:, j + 96: j + 128].astype(np.uint8)
        ql[:, ci * 64: ci * 64 + 32] = (q1 & 0x0F) | ((q3 & 0x0F) << 4)
        ql[:, ci * 64 + 32: ci * 64 + 64] = (q2 & 0x0F) | ((q4 & 0x0F) << 4)
        qh[:, ci * 32: ci * 32 + 32] = (q1 >> 4) | ((q2 >> 4) << 2) | ((q3 >> 4) << 4) | ((q4 >> 4) << 6)

    out = np.empty((nb, 210), dtype=np.uint8)
    out[:, 0:128] = ql
    out[:, 128:192] = qh
    out[:, 192:208] = sc_i.view(np.uint8)
    out[:, 208:210] = d16.view(np.uint8).reshape(nb, 2)
    return out.reshape(nb * 210)


def dequantize_q6_k_ref_blocks(data):
    """data: (nb, 210) uint8 -> (nb,256) float32 (reference dequant, no gguf import)."""
    nb = data.shape[0]
    ql = data[:, 0:128]
    qh = data[:, 128:192]
    sc = data[:, 192:208].view(np.int8).astype(np.float32)
    d = data[:, 208:210].view(np.float16).astype(np.float32)
    y = np.empty((nb, 2, 4, 32), dtype=np.float32)
    for ci, off in enumerate((0, 64)):
        qlc = ql[:, off: off + 64]
        qhc = qh[:, ci * 32: ci * 32 + 32]
        q1 = ((qlc[:, 0:32] & 0x0F) | (((qhc >> 0) & 3) << 4)).astype(np.int8) - 32
        q2 = ((qlc[:, 32:64] & 0x0F) | (((qhc >> 2) & 3) << 4)).astype(np.int8) - 32
        q3 = (((qlc[:, 0:32] >> 4) & 0x0F) | (((qhc >> 4) & 3) << 4)).astype(np.int8) - 32
        q4 = (((qlc[:, 32:64] >> 4) & 0x0F) | (((qhc >> 6) & 3) << 4)).astype(np.int8) - 32
        # scales indexing in ggml dequant: sc[is + 0], sc[is+2], sc[is+4], sc[is+6] where is=l//16, sc pointer advances by 8 per chunk
        s0 = sc[:, ci * 8 + 0: ci * 8 + 2]
        s1 = sc[:, ci * 8 + 2: ci * 8 + 4]
        s2 = sc[:, ci * 8 + 4: ci * 8 + 6]
        s3 = sc[:, ci * 8 + 6: ci * 8 + 8]
        y[:, ci, 0, :] = d * s0[:, None].repeat(16, 1) * 0 + d * np.zeros((nb, 32), np.float32)  # placeholder replaced below
        y[:, ci, 0, :] = d * s0[:, 0][:, None] * q1[:, :16]  # will be overwritten properly below
    raise RuntimeError("use gguf.quants for reference dequant")


if __name__ == "__main__":
    import time
    rng = np.random.default_rng(0)
    x = rng.normal(0, 0.05, size=(512, 256)).astype(np.float32)
    t0 = time.time()
    b = quantize_q6_k(x)
    print("quantize 512 blocks in %.2fs -> %d bytes" % (time.time() - t0, b.size))
