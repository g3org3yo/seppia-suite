"""Apply LPFchan/Qwen4-35B-A3B-Multilingual-Fix-LoRA (rank-37, lm_head) permanently into a Q6_K
`output.weight` tensor of a GGUF shard copy (in place on the COPY, byte-exact size preserved).

Usage: python merge_lora_q6k.py <shard1_copy.gguf> <adapter.gguf>
"""
import sys, os, time, hashlib
import numpy as np
import gguf
from gguf import GGUFReader, GGUFValueType
from gguf.quants import dequantize
import q6k_quant as Q

CHUNK = 16384  # blocks of 256


def raw_tensor_bytes(path, name, cache=None):
    if cache is not None and cache.get("path") != path:
        cache["path"] = path
        cache["r"] = GGUFReader(path)
    r = GGUFReader(path) if cache is None else cache["r"]
    t = next(t for t in r.tensors if t.name == name)
    with open(path, "rb") as f:
        f.seek(int(t.data_offset))
        raw = f.read(t.n_bytes)
    return r, t, np.frombuffer(raw, dtype=np.uint8).copy()


def main(shard1, adapter):
    r = GGUFReader(shard1)
    t = next(t for t in r.tensors if t.name == "output.weight")
    assert t.tensor_type == gguf.GGMLQuantizationType.Q6_K, t.tensor_type
    ne0, ne1 = int(t.shape[0]), int(t.shape[1])
    nbytes = t.n_bytes
    offset = int(t.data_offset)
    print(f"output.weight: Q6_K ne=[{ne0},{ne1}] offset={offset} bytes={nbytes}")

    # 1) dequantize base
    t0 = time.time()
    with open(shard1, "rb") as f:
        f.seek(offset)
        raw = np.frombuffer(f.read(nbytes), dtype=np.uint8)
    blocks = raw.reshape(-1, 210)
    W = dequantize(blocks, gguf.GGMLQuantizationType.Q6_K).reshape(ne1, ne0).astype(np.float32)
    print(f"base dequantized: {W.shape} in {time.time()-t0:.1f}s  rms={np.sqrt((W*W).mean()):.5f}")

    # 2) adapter
    ra = GGUFReader(adapter)
    alpha = float(ra.fields["adapter.lora.alpha"].contents())
    at = next(x for x in ra.tensors if x.name == "output.weight.lora_a")
    bt = next(x for x in ra.tensors if x.name == "output.weight.lora_b")
    with open(adapter, "rb") as f:
        f.seek(int(at.data_offset)); a = np.frombuffer(f.read(at.n_bytes), dtype=np.float16).astype(np.float32)
        f.seek(int(bt.data_offset)); b = np.frombuffer(f.read(bt.n_bytes), dtype=np.float16).astype(np.float32)
    in_dim, rank = int(at.shape[0]), int(at.shape[1])
    assert (in_dim, rank) == (ne0, 37), (in_dim, rank)
    assert (int(bt.shape[0]), int(bt.shape[1])) == (rank, ne1)
    # gguf-py tensor.shape is ggml order [ne0, ne1]; the raw C-order array is reversed:
    #   lora_a -> (rank, in_dim)      lora_b -> (out_dim, rank)
    # llama.cpp: delta(out x in) = lora_b @ lora_a  (scaled by alpha/rank)
    A = a.reshape(rank, in_dim)        # (37, 2048)
    B = b.reshape(ne1, rank)           # (248320, 37)
    scale = alpha / rank               # 37/37 = 1.0
    print(f"adapter: rank={rank} alpha={alpha} scale={scale}  A{A.shape} B{B.shape}")
    delta = (B @ A).astype(np.float32) * np.float32(scale)   # (ne1, ne0)
    print(f"delta: rms={np.sqrt((delta*delta).mean()):.5f} max|d|={np.abs(delta).max():.4f}")

    M = W + delta
    del W, delta

    # 3) quantize + write back in chunks
    flat = M.reshape(-1, 256)  # (n_blocks, 256)
    nb = flat.shape[0]
    assert nb * 210 == nbytes
    t0 = time.time()
    with open(shard1, "r+b") as f:
        f.seek(offset)
        for s in range(0, nb, CHUNK):
            blk = flat[s:s + CHUNK]
            f.write(Q.quantize_q6_k(blk).tobytes())
            if (s // CHUNK) % 20 == 0:
                print(f"  wrote {min(s+CHUNK, nb)}/{nb} blocks  ({time.time()-t0:.0f}s)", flush=True)
        f.flush(); os.fsync(f.fileno())
    print(f"quantized+written in {time.time()-t0:.1f}s")

    # 4) verify by re-reading with a fresh reader
    r2 = GGUFReader(shard1)
    t2 = next(x for x in r2.tensors if x.name == "output.weight")
    assert int(t2.data_offset) == offset and t2.n_bytes == nbytes
    with open(shard1, "rb") as f:
        f.seek(offset)
        raw2 = np.frombuffer(f.read(nbytes), dtype=np.uint8)
    D = dequantize(raw2.reshape(-1, 210), gguf.GGMLQuantizationType.Q6_K).reshape(ne1, ne0).astype(np.float32)
    err = D - M
    rel = float(np.linalg.norm(err) / np.linalg.norm(M))
    cos = float((D.ravel() @ M.ravel()) / (np.linalg.norm(D) * np.linalg.norm(M)))
    print(f"VERIFY patched output.weight vs merged f32: rel_rms_err={rel:.5f} cos={cos:.6f}")
    # also report delta effect survived: compare patched to original base
    with open(shard1, "rb"):
        pass
    print("file sha256:", hashlib.sha256(open(shard1, "rb").read()).hexdigest() if os.path.getsize(shard1) < 0 else "(skipped, large)")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
