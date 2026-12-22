from __future__ import annotations
from dataclasses import dataclass
from typing import Generic,TypeVar,Mapping,Any
T=TypeVar('T')

@dataclass(frozen=True)
class ChronologicalSplit(Generic[T]):
    train:tuple[T,...]
    validation:tuple[T,...]
    test:tuple[T,...]

@dataclass(frozen=True)
class FrozenParameters:
    values:Mapping[str,Any]
    selected_through:int

def _positive_sizes(*sizes):
    if any(type(size) is not int or size <= 0 for size in sizes):
        raise ValueError('sizes must be positive integers')

def chronological_split(rows,*,train_size:int,validation_size:int,test_size:int)->ChronologicalSplit:
    _positive_sizes(train_size,validation_size,test_size)
    xs=tuple(rows)
    total=train_size+validation_size+test_size
    if total>len(xs): raise ValueError('split exceeds available rows')
    return ChronologicalSplit(xs[:train_size],xs[train_size:train_size+validation_size],xs[train_size+validation_size:total])

def walk_forward_folds(rows,*,train_size:int,validation_size:int,test_size:int,step:int):
    _positive_sizes(train_size,validation_size,test_size,step)
    xs=tuple(rows); out=[]
    width=train_size+validation_size+test_size
    start=0
    while start+width<=len(xs):
        chunk=xs[start:start+width]
        out.append(chronological_split(chunk,train_size=train_size,validation_size=validation_size,test_size=test_size))
        start+=step
    return tuple(out)

def freeze_parameters(values,*,selected_through:int)->FrozenParameters:
    return FrozenParameters(dict(values),selected_through)
