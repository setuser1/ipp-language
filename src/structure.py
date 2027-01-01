"""Shared struct and typedef metadata used by code generation."""


class StructInfo:
    """Information about a struct definition."""

    def __init__(self, name, fields, size=0, alignment=1):
        self.name = name
        self.fields = fields
        self.size = size
        self.alignment = alignment
        self.offset_of = {}


class TypedefInfo:
    """Information about a typedef alias."""

    def __init__(self, alias, actual_type):
        self.alias = alias
        self.actual_type = actual_type
