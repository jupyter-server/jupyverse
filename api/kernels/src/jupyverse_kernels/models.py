from typing import Annotated

from pydantic import BaseModel, Field, StrictInt, StrictStr


class KernelInfo(BaseModel):
    name: str | None = None
    id: str | None = None


class CreateSession(BaseModel):
    kernel: KernelInfo
    name: str
    path: str
    type: str


class Kernel(BaseModel):
    id: str
    name: str
    last_activity: str
    execution_state: str
    connections: int


class Notebook(BaseModel):
    path: str
    name: str


class Session(BaseModel):
    id: str
    path: str
    name: str
    type: str
    kernel: Kernel
    notebook: Notebook


class CellExecution(BaseModel):
    cell_id: str
    source_hash: StrictStr


class ExecutionBatch(BaseModel):
    document_id: Annotated[str, Field(min_length=1)]
    cells: Annotated[list[CellExecution], Field(min_length=1)]
    client_id: str | None = None
    sequence: Annotated[StrictInt, Field(ge=0)] | None = None
    request_id: str | None = None


class Execution(BaseModel):
    document_id: str
    cell_id: str
