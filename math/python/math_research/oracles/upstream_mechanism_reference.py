"""Independent mathematical reference oracles for structural operators.

No import of production structural modules. Tiny tensors only; float64 reference.
These equations check adaptations, NOT original AlphaFold parameter equivalence.
"""
from __future__ import annotations
import math

def _inputs(*tensors, masks=(), cells=0):
    import torch
    if type(cells) is not int or cells > 1_000_000:
        raise ValueError("reference compute budget exceeded")
    if any(not isinstance(x, torch.Tensor) or x.device.type != 'cpu'
           or x.dtype not in (torch.float32,torch.float64)
           or not torch.isfinite(x).all() for x in tensors):
        raise ValueError("finite CPU floating tensors required")
    if any(not isinstance(x,torch.Tensor) or x.device.type != 'cpu'
           or x.dtype != torch.bool for x in masks):
        raise ValueError("CPU boolean masks required")

def _result(value):
    import torch
    if not torch.isfinite(value).all():
        raise ValueError("nonfinite reference result")
    return value


def outer_product_reference(left, right, mask):
    """left/right [S,N,D]; mask [S,N]. Return [N,N,D,D], count normalized."""
    import torch
    _inputs(left,right,masks=(mask,))
    if left.ndim != 3 or any(x<=0 for x in left.shape):
        raise ValueError("nonempty rank-three inputs required")
    s, n, d = left.shape
    _inputs(left,right,masks=(mask,),cells=s*n*n*d*d)
    if right.shape != (s,n,d) or mask.shape != (s,n):
        raise ValueError("shape mismatch")
    out = left.new_zeros((n,n,d,d))
    for i in range(n):
        for j in range(n):
            valid = [k for k in range(s) if bool(mask[k,i]) and bool(mask[k,j])]
            if valid:
                for k in valid:
                    for a in range(d):
                        for b in range(d):
                            out[i,j,a,b] += left[k,i,a] * right[k,j,b]
                out[i,j] /= len(valid)
    return _result(out)


def triangle_reference(left, right, mask, *, incoming):
    """left/right [N,N,D], binary mask [N,N], return [N,N,D]."""
    import torch
    _inputs(left,right,masks=(mask,))
    if left.ndim != 3 or any(x<=0 for x in left.shape) or left.shape[0] != left.shape[1] or type(incoming) is not bool:
        raise ValueError("nonempty square rank-three inputs and boolean direction required")
    n, _, d = left.shape
    _inputs(left,right,masks=(mask,),cells=n*n*n*d)
    if right.shape != left.shape or mask.shape != (n,n):
        raise ValueError("shape mismatch")
    out = left.new_zeros((n,n,d))
    for i in range(n):
        for j in range(n):
            if not bool(mask[i,j]):
                continue
            for k in range(n):
                if incoming:
                    if bool(mask[k,i]) and bool(mask[k,j]):
                        out[i,j] += left[k,i] * right[k,j]
                elif bool(mask[i,k]) and bool(mask[j,k]):
                    out[i,j] += left[i,k] * right[j,k]
    return _result(out)


def attention_reference(q, k, v, bias, key_mask, query_mask=None):
    """q/k/v [N,H,D], bias [H,N,N], key_mask [N], output [N,H,D]."""
    import torch
    _inputs(q,k,v,bias,masks=(key_mask,) if query_mask is None else (key_mask,query_mask))
    if q.ndim != 3 or any(x<=0 for x in q.shape):
        raise ValueError("nonempty rank-three attention required")
    n,h,d=q.shape
    _inputs(q,k,v,bias,cells=n*n*h*d)
    if k.shape != q.shape or v.shape != q.shape or bias.shape != (h,n,n):
        raise ValueError("attention shape mismatch")
    if key_mask.shape != (n,) or (query_mask is not None and query_mask.shape != (n,)):
        raise ValueError("attention mask shape mismatch")
    out=q.new_zeros(q.shape)
    for i in range(n):
        if query_mask is not None and not bool(query_mask[i]):
            continue
        keys=[j for j in range(n) if bool(key_mask[j])]
        if not keys:
            continue
        for head in range(h):
            scores=torch.stack([(q[i,head]*k[j,head]).sum()/math.sqrt(d)+bias[head,i,j] for j in keys])
            if not torch.isfinite(scores).all():
                raise ValueError("nonfinite attention scores")
            weights=torch.softmax(scores,0)
            for w,j in zip(weights,keys):
                out[i,head] += w*v[j,head]
    return _result(out)
