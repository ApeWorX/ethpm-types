from typing import Any, Literal

from eth_abi import encode, grammar, is_encodable
from eth_abi.packed import encode_packed
from eth_utils import encode_hex, keccak, to_hex
from pydantic import ConfigDict, Field, model_validator

from eth_pydantic_types import HexBytes, HexStr32
from eth_pydantic_types.utils import PadDirection
from ethpm_types.base import BaseModel
from ethpm_types.utils import parse_signature


class ABIType(BaseModel):
    name: str | None = None
    """
    The name attached to the type, such as the input name of
    a function.
    """

    type: "str | ABIType"
    """
    The value-type, such as ``address`` or ``address[]``.
    """

    components: list["ABIType"] | None = None
    """
    A field of sub-types that makes up this type.
    Tuples and structs tend to have this field.
    """

    internal_type: str | None = Field(default=None, alias="internalType")
    """
    Another name for the type. Sometimes, compilers are able to populate
    this field with the struct or enum name.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    @model_validator(mode="before")
    @classmethod
    def validate_model(cls, model):
        if "internal_type" in model and not model.get("internalType"):
            model["internalType"] = model.pop("internal_type")

        return model

    @property
    def canonical_type(self) -> str:
        """
        The low-level type recognized by the virtual machine.
        For example, a tuple is converted to comma-separated string
        of its components.
        """

        if "tuple" in self.type and self.components:  # NOTE: 2nd condition just to satisfy mypy
            value = f"({','.join(m.canonical_type for m in self.components)})"
            if "[" in self.type:
                # Keep every dimension, e.g. ``tuple[2][3]`` -> ``(...)[2][3]``.
                suffix = str(self.type)
                value += suffix[suffix.index("[") :]

            return value

        elif isinstance(self.type, str):
            return self.type

        else:
            # Recursively discover the canonical type
            return self.type.canonical_type

    @property
    def signature(self) -> str:
        """
        If the type has name, returns ``"<canonical_type> <name>"``.
        Else, returns ``"<canonical_type>"``.
        """

        return f"{self.canonical_type} {self.name}" if self.name else self.canonical_type

    @property
    def is_array(self) -> bool:
        """
        ``True`` if the type is an array, such as ``uint256[]``,
        ``uint8[3]`` or ``tuple[][2]``.
        """

        if isinstance(self.type, ABIType):
            return self.type.is_array

        return self.type.endswith("]")

    @property
    def array_type(self) -> "ABIType | None":
        """
        The type of the items in the array, or ``None`` if the type
        is not an array. Only the last dimension is removed, so the
        array type of ``uint256[][]`` is ``uint256[]``. The array type
        of ``tuple[]`` is a ``tuple`` with the same components.
        """

        if not self.is_array:
            return None

        elif isinstance(self.type, ABIType):
            return self.type.array_type

        update: dict[str, Any] = {"type": self.type[: self.type.rindex("[")]}
        if self.internal_type and self.internal_type.endswith("]"):
            # Keep the internal type in sync, e.g. ``struct Foo[]`` -> ``struct Foo``.
            update["internal_type"] = self.internal_type[: self.internal_type.rindex("[")]

        return self.model_copy(update=update)


class EventABIType(ABIType):
    """
    ABI types describing event ABIs defined in contracts.
    """

    indexed: bool = False
    """
    Whether you can search logs based on this ABI type.
    **NOTE**: Only event ABI types should have this field
    """

    @property
    def signature(self) -> str:
        """
        The event signature.
        Will include the canonical type as well as the
        name if it has one. Also notes indexed types.
        """

        sig = self.canonical_type

        # For events (handles both None and False conditions)
        if self.indexed:
            sig += " indexed"
        if self.name:
            sig += f" {self.name}"

        return sig


class BaseABI(BaseModel):
    def __hash__(self) -> int:
        if hasattr(self, "selector"):
            return hash(self.selector)

        elif isinstance(self, (FallbackABI, ReceiveABI)):
            # NOTE: Essentially the same as `self.selector` since no args
            return hash(self.signature)

        raise TypeError(f"unhashable type: '{type(self)}'")


class ConstructorABI(BaseABI):
    """
    An ABI describing a contract constructor.
    **NOTE**: The constructor ABI does not have a ``name`` property.
    """

    type: Literal["constructor"] = "constructor"
    """The value ``"constructor"``."""

    stateMutability: str = "nonpayable"
    """
    Can be either ``"payable"`` or ``"nonpayable"``.
    Defaults to the value ``"nonpayable"``.
    """

    inputs: list[ABIType] = []
    """
    Contract constructor arguments.
    """

    @property
    def is_payable(self) -> bool:
        """
        Returns ``True`` if the contract accepts currency upon deployment.
        """

        return self.stateMutability == "payable"

    @property
    def signature(self) -> str:
        """
        String representing the function signature, which includes the arg names and types,
        for display purposes only.
        """

        input_args = ", ".join(i.signature for i in self.inputs)
        return f"constructor({input_args})"

    @property
    def selector(self) -> str:
        """
        String representing the constructor selector.
        """

        input_names = ",".join(i.canonical_type for i in self.inputs)
        return f"constructor({input_names})"


class FallbackABI(BaseABI):
    """
    An ABI dedicated to receiving unknown method selectors.
    **NOTE**: The fallback ABI does not have a name property.
    """

    type: Literal["fallback"] = "fallback"
    """The value ``"fallback"``."""

    stateMutability: str = "nonpayable"
    """
    Can be either ``"payable"`` or ``"nonpayable"``.
    Defaults to the value ``"nonpayable"``.
    """

    @property
    def is_payable(self) -> bool:
        """
        Returns ``True`` if the fallback accepts currency.
        """

        return self.stateMutability == "payable"

    @property
    def signature(self) -> str:
        """
        String representing the function signature for display purposes only.
        """
        return "fallback()"


class ReceiveABI(BaseABI):
    """
    An ABI dedicated to receiving currency from transactions with unknown
    method selectors.
    **NOTE**: The `receive` ABI does not have name field.
    """

    type: Literal["receive"] = "receive"
    """The value ``"receive"``."""

    stateMutability: Literal["payable"]
    """The value ``"payable"``."""

    @property
    def is_payable(self) -> bool:
        """
        Always returns ``True`` as receive methods are intended
        to receive money.
        """

        return True

    @property
    def signature(self) -> str:
        """
        String representing the function signature for display purposes only.
        """
        return "receive()"


class MethodABI(BaseABI):
    """
    An ABI representing a method you can invoke from a contact.
    """

    type: Literal["function"] = "function"
    """The value ``"function"``."""

    name: str
    """The name of the method."""

    stateMutability: str = "nonpayable"
    """
    Can be either ``"payable"`` or ``"nonpayable"``.
    Defaults to the value ``"nonpayable"``.
    """

    inputs: list[ABIType] = []
    """
    Inputs to the method as :class:`~ethpm_types.abi.ABIType` objects.
    """

    outputs: list[ABIType] = []
    """
    What the method returns as :class:`~ethpm_types.abi.ABIType` objects.
    """

    @property
    def is_payable(self) -> bool:
        """
        Whether the method expects currency or not.
        """

        return self.stateMutability == "payable"

    @property
    def is_stateful(self) -> bool:
        """
        Whether the method alters the state of the blockchain
        (and likely requires a transaction).
        """

        return self.stateMutability not in ("view", "pure")

    @property
    def selector(self) -> str:
        """
        String representing the function selector, used to compute ``method_id``.
        """
        # NOTE: There is no space between input args for selector
        input_names = ",".join(i.canonical_type for i in self.inputs)
        return f"{self.name}({input_names})"

    @property
    def signature(self) -> str:
        """
        String representing the function signature, which includes the arg names and types,
        and output names and type(s) (if any) for display purposes only.
        """
        input_args = ", ".join(i.signature for i in self.inputs)
        output_args = ""

        if self.outputs:
            output_args = " -> "
            if len(self.outputs) > 1:
                output_args += "(" + ", ".join(o.canonical_type for o in self.outputs) + ")"

            else:
                output_args += self.outputs[0].canonical_type

        return f"{self.name}({input_args}){output_args}"

    @classmethod
    def from_signature(cls, sig: str) -> "MethodABI":
        """
        Create an MethodABI instance from a method signature.

        **NOTE**: Method return types and state mutability are not included in signatures.
                  Therefore, they will not necessarily be accurate in the resulting MethodABI
                  instance.
        """
        name, inputs, outputs = parse_signature(sig)
        input_abis = [ABIType(name=name, type=type_) for type_, _, name in inputs]
        output_abis = [ABIType(type=type_) for type_ in outputs]
        return cls(name=name, inputs=input_abis, outputs=output_abis)


class EventABI(BaseABI):
    """
    An ABI describing an event-type defined in a contract.
    """

    type: Literal["event"] = "event"
    """The value ``"event"``."""

    name: str
    """The name of the event."""

    inputs: list[EventABIType] = []
    """
    Event properties defined as :class:`~ethpm_types.abi.EventABIType` objects.
    """

    anonymous: bool = False
    """``True`` if the event has no name."""

    @property
    def selector(self) -> str:
        """
        String representing the event selector, used to compute ``event_id``.
        """
        # NOTE: There is no space between input args for selector
        input_names = ",".join(i.canonical_type for i in self.inputs)
        return f"{self.name}({input_names})"

    @property
    def signature(self) -> str:
        """
        String representing the event signature, which includes the arg names and types,
        and output names and type(s) (if any) for display purposes only.
        """
        input_args = ", ".join(i.signature for i in self.inputs)
        return f"{self.name}({input_args})"

    @classmethod
    def from_signature(cls, sig: str) -> "EventABI":
        """Create an EventABI instance from an event signature."""
        name, inputs, _ = parse_signature(sig)
        input_abis = [
            EventABIType(name=name, indexed=(indexed == "indexed"), type=type_)
            for type_, indexed, name in inputs
        ]
        return cls(name=name, inputs=input_abis)

    def encode_topics(self, inputs: dict[str, Any]) -> list[str | list[str] | None]:
        """
        Encode the given input data into a topics list, useful for log-filtering.
        Missing topics correspond to None values in the returns list, which work
        as wildcards in eth_getLogs. Anonymous events have no signature topic, so
        their indexed arguments start at ``topics[0]``.

        Args:
            inputs (dict[str, Any]): Input data that will be encoded.

        Returns:
            list[Optional[str]]: Encoded topics.
        """
        # Anonymous events omit keccak(signature). Indexed args occupy topics[0..].
        topics: list[str | list[str] | None] = []
        if not self.anonymous:
            topics.append(str(to_hex(HexBytes(keccak(text=self.selector)))))

        for ipt in self.inputs:
            if not ipt.indexed:
                continue

            name = getattr(ipt, "name", str(ipt))
            if name and name in inputs:
                topic = encode_topic_value(ipt.canonical_type, inputs[name])
                topics.append(topic)
            else:
                # Wildcard.
                topics.append(None)

        # Remove trailing wildcards, since they don't do anything.
        # An anonymous event with no indexed values leaves this list empty.
        while topics and topics[-1] is None:
            topics.pop()

        return topics


def encode_topic_value(abi_type, value) -> str | list[str] | None:
    """
    Encode a single topic.

    Indexed value types are stored as their ABI word, so a ``bytesN`` topic is right-padded.
    Indexed arrays, structs, ``string`` and ``bytes`` are stored as the keccak256 of their
    in-place encoding (see "Encoding of Indexed Event Parameters" in the Solidity ABI spec).
    A list of values means "any of these". For an array or struct type, a list that is a valid
    value of that type is the value itself, so pass a list of values (e.g. ``[[1, 2], [3, 4]]``)
    to match any of them. This means a list of ``bytes`` topic hashes for a ``bytes32[]`` or
    ``bytes[]`` input, or of hex-str hashes for a ``string[]`` input, is read as the array. A
    32-byte ``bytes`` value for an array, struct or ``string`` type is taken as the
    already-hashed topic.

    Args:
        abi_type (str): The ABI type of the topic.
        value (Any): The value to encode.

    Returns:
        str: a hex-str of th encoded topic value.
    """
    if value is None:
        return None

    type_str = abi_type.canonical_type if isinstance(abi_type, ABIType) else str(abi_type)
    parsed = grammar.parse(type_str)
    is_array_or_struct = bool(parsed.arrlist) or isinstance(parsed, grammar.TupleType)
    if isinstance(value, (list, tuple)):
        if is_array_or_struct and is_encodable(type_str, value):
            return encode_hex(keccak(_encode_indexed_value(parsed, value)))

        # NOTE: Assume this is just list[str] at this point (hence type-ignore).
        return [encode_topic_value(abi_type, v) for v in value]  # type: ignore

    elif parsed.is_dynamic and not is_array_or_struct:
        if parsed.base == "string" and not isinstance(value, str):
            if isinstance(value, bytes) and len(value) == 32:
                # Already-hashed topic, such as a decoded indexed string.
                return to_hex(value)

            # Bytes or int or something.
            value = to_hex(value)

        return encode_hex(keccak(encode_packed([type_str], [value])))

    elif isinstance(value, str) and not is_array_or_struct and parsed.base == "bytes":
        # ``bytesN`` only encodes from bytes.
        value = HexBytes(value)

    if is_encodable(type_str, value):
        # Value types are stored as their ABI word, so ``bytesN`` is right-padded.
        return encode_hex(encode([type_str], [value]))

    # A loose value, such as a short hex-str address, or an already-hashed
    # array or struct topic.
    return HexStr32.__eth_pydantic_validate__(value, pad=PadDirection.LEFT)


def _encode_indexed_value(parsed, value) -> bytes:
    # In-place encoding of an indexed array or struct: element / member encodings,
    # each padded to a multiple of 32 bytes, with no offsets or length prefixes.
    if parsed.arrlist:
        parts = [_encode_indexed_value(parsed.item_type, v) for v in value]
    elif isinstance(parsed, grammar.TupleType):
        parts = [_encode_indexed_value(t, v) for t, v in zip(parsed.components, value, strict=True)]
    elif parsed.is_dynamic:
        # string or bytes.
        return value.encode() if isinstance(value, str) else bytes(value)
    else:
        return encode([parsed.to_type_str()], [value])

    return b"".join(part + b"\x00" * (-len(part) % 32) for part in parts)


def is_dynamic_sized_type(abi_type: ABIType | str) -> bool:
    parsed = grammar.parse(str(abi_type))
    return parsed.is_dynamic


class ErrorABI(BaseABI):
    """
    An ABI describing an error-type defined in a contract.
    """

    type: Literal["error"] = "error"
    """The value ``"error"``."""

    name: str
    """The name of the error."""

    inputs: list[ABIType] = []
    """
    Inputs when raising the error defined as
    :class:`~ethpm_types.abi.ABIType` objects.
    """

    @property
    def selector(self) -> str:
        """
        String representing the event selector, used to compute ``event_id``.
        """
        # NOTE: There is no space between input args for selector
        input_names = ",".join(i.canonical_type for i in self.inputs)
        return f"{self.name}({input_names})"

    @property
    def signature(self) -> str:
        """
        String representing the event signature, which includes the arg names and types,
        and output names and type(s) (if any) for display purposes only.
        """
        input_args = ", ".join(i.signature for i in self.inputs)
        return f"{self.name}({input_args})"


class StructABI(BaseABI):
    """
    An ABI describing a struct-type defined in a contract.
    """

    type: Literal["struct"] = "struct"
    """The value ``"struct"``."""

    name: str
    """The name of the struct."""

    members: list[ABIType]
    """The properties that compose the struct."""

    model_config = ConfigDict(extra="allow")

    @property
    def selector(self) -> str:
        """
        String representing the struct selector.
        """
        # NOTE: There is no space between input args for selector
        input_names = ",".join(i.canonical_type for i in self.members)
        return f"{self.name}({input_names})"

    @property
    def signature(self) -> str:
        """
        String representing the struct signature, which includes the member names and types,
        and offsets (if any) for display purposes only.
        """
        members_str = ", ".join(m.signature for m in self.members)
        return f"{self.name}({members_str})"


class UnprocessedABI(BaseABI):
    """
    An ABI representing an unknown entity.
    This is useful for supporting custom compiler types,
    such as types defined in L2 ecosystems but are not
    in Ethereum.
    """

    type: str
    """The type name as a string."""

    @property
    def signature(self) -> str:
        """
        The full ABI JSON output, as we are unable to know
        a more useful-looking signature.
        """

        return self.model_dump_json()


ABI = (
    ConstructorABI
    | FallbackABI
    | ReceiveABI
    | MethodABI
    | EventABI
    | ErrorABI
    | StructABI
    | UnprocessedABI
)
