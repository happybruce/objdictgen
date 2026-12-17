"""Import and export editable CANopen device configuration files."""

import copy
import os
import re

import node
from eds_utils import ACCESS_TRANSLATE


SECTION = re.compile(r"(?m)^\[([^\]\r\n]+)\][^\r\n]*(?:\r?\n|$)")
OBJECT = re.compile(r"^(?:0x)?([0-9a-f]{1,4})(?:sub([0-9a-f]{1,2})|(name|value))?$", re.I)


def _sections(content):
    matches = list(SECTION.finditer(content))
    sections = []
    seen = set()
    for pos, match in enumerate(matches):
        name = match.group(1).strip()
        key = name.upper()
        if key in seen:
            raise ValueError(f"Duplicate DCF section [{name}]")
        seen.add(key)
        end = matches[pos + 1].start() if pos + 1 < len(matches) else len(content)
        sections.append((name, content[match.start():end]))
    return sections


def _fields(text):
    result = {}
    for line in text.splitlines()[1:]:
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        if "=" not in line:
            raise ValueError(f"Invalid DCF line: {line}")
        key, value = line.split("=", 1)
        key = key.strip().upper()
        if key in result:
            raise ValueError(f"Duplicate DCF attribute: {key}")
        result[key] = value.split(";", 1)[0].strip()
    return result


def _number(value):
    return int(value, 16 if value.lower().startswith(("0x", "-0x", "+0x")) else 10)


def _value(value, datatype):
    if datatype in (0x09, 0x0A, 0x0B, 0x0F):
        if "$NODEID" in value.upper():
            raise ValueError("$NODEID is not supported in DCF string values")
        return value
    if value.upper().startswith("$NODEID"):
        if not re.fullmatch(r"\$NODEID(?:\s*\+\s*(?:0[xX][0-9a-fA-F]+|[0-9]+))?", value, re.I):
            raise ValueError(f"Invalid $NODEID formula: {value}")
        return f'"{value}"'
    if datatype in (0x08, 0x11):
        return float(value)
    number = _number(value)
    if datatype == 1:
        if number not in (0, 1):
            raise ValueError(f"Invalid BOOLEAN value: {value}")
        return bool(number)
    return number


def _entry_value(fields, datatype):
    for key in ("PARAMETERVALUE", "DEFAULTVALUE"):
        if fields.get(key, "") != "":
            return _value(fields[key], datatype)
    default = node.FindTypeDefaultValue(datatype, node.MappingDictionary)
    if default is None:
        raise ValueError(f"Unsupported DCF DataType 0x{datatype:04X}")
    return default


def _subinfo(fields, section):
    try:
        kind = _number(fields.get("OBJECTTYPE", "7"))
        datatype = _number(fields.get("DATATYPE", "15") if kind == 2 else fields["DATATYPE"])
        access = ACCESS_TRANSLATE[fields["ACCESSTYPE"].upper()]
        name = fields["PARAMETERNAME"]
        pdo = _number(fields.get("PDOMAPPING", "0")) == 1
    except (KeyError, ValueError) as exc:
        raise ValueError(f"Invalid object definition [{section}]: {exc}") from exc
    if node.FindTypeName(datatype, node.MappingDictionary) is None:
        raise ValueError(f"Unsupported DataType 0x{datatype:04X} in [{section}]")
    info = {"name": name, "type": datatype, "access": access, "pdo": pdo,
            "_dcf_literal_name": True}
    if fields.get("DEFAULTVALUE", ""):
        info["default"] = _value(fields["DEFAULTVALUE"], datatype)
    return info


def GenerateDCFNode(filepath):
    try:
        with open(filepath, "r", encoding="utf-8-sig", newline="") as stream:
            content = stream.read()
        sections = _sections(content)
        objects = {}
        auxiliary = {}
        metadata = {}
        for name, text in sections:
            match = OBJECT.fullmatch(name)
            if not match:
                metadata[name.upper()] = _fields(text)
                continue
            index = int(match.group(1), 16)
            subindex = int(match.group(2), 16) if match.group(2) is not None else None
            suffix = match.group(3)
            if suffix:
                key = (index, suffix.lower())
                if key in auxiliary:
                    raise ValueError(f"Duplicate DCF section [{name}]")
                auxiliary[key] = _fields(text)
            else:
                obj = objects.setdefault(index, {"subindexes": {}})
                if subindex is None:
                    if "fields" in obj:
                        raise ValueError(f"Duplicate DCF object [{name}]")
                    obj["fields"] = _fields(text)
                else:
                    if subindex in obj["subindexes"]:
                        raise ValueError(f"Duplicate DCF subindex [{name}]")
                    obj["subindexes"][subindex] = _fields(text)
        if not objects:
            raise ValueError("No DCF objects found")

        commissioning = metadata.get("DEVICECOMISSIONING", metadata.get("DEVICECOMMISSIONING", {}))
        deviceinfo = metadata.get("DEVICEINFO", {})
        result = node.Node(
            name=commissioning.get("NODENAME", deviceinfo.get("PRODUCTNAME", "")),
            id=_number(commissioning.get("NODEID", "0")),
            description=metadata.get("FILEINFO", {}).get("DESCRIPTION", ""),
        )
        result.DCFSubindexZero = {}
        for index, obj in objects.items():
            if "fields" not in obj:
                raise ValueError(f"Missing object section [{index:04X}]")
            fields = obj["fields"]
            kind = _number(fields.get("OBJECTTYPE", "7"))
            name = fields.get("PARAMETERNAME")
            if not name or kind not in (2, 7, 8, 9):
                raise ValueError(f"Invalid object type or name in [{index:04X}]")
            if kind in (2, 7):
                if obj["subindexes"] or (index, "name") in auxiliary or (index, "value") in auxiliary:
                    raise ValueError(f"Scalar object [{index:04X}] has subindexes")
                info = _subinfo(fields, f"{index:04X}")
                result.AddMappingEntry(index, name=name, struct=node.var)
                result.AddMappingEntry(index, 0, values=info)
                result.AddEntry(index, 0, _entry_value(fields, info["type"]))
                continue

            subindexes = obj["subindexes"]
            if "COMPACTSUBOBJ" in fields:
                count = _number(fields["COMPACTSUBOBJ"])
                if subindexes:
                    raise ValueError(f"Compact object [{index:04X}] has explicit subindexes")
                names = auxiliary.get((index, "name"), {})
                values = auxiliary.get((index, "value"), {})
                if any(int(key) < 1 or int(key) > count
                       for key in list(names) + list(values) if key.isdigit()):
                    raise ValueError(f"Compact object [{index:04X}] has an out-of-range subindex")
                for sub in range(1, count + 1):
                    subfields = fields.copy()
                    subfields["PARAMETERNAME"] = names.get(str(sub), f"{name} {sub}")
                    if str(sub) in values:
                        subfields["PARAMETERVALUE"] = values[str(sub)]
                    subindexes[sub] = subfields
            if not subindexes:
                raise ValueError(f"No subindexes in [{index:04X}]")
            max_subindex = max(subindexes)
            if max_subindex > 254:
                raise ValueError(f"Too many subindexes in [{index:04X}]")
            result.AddMappingEntry(index, name=name, struct=node.array)
            subzero = subindexes.get(0, {})
            zero_info = (_subinfo(subzero, f"{index:04X}sub0") if subzero else
                         {"name": "Number of Entries", "type": 5, "access": "ro",
                          "pdo": False, "_dcf_literal_name": True})
            result.AddMappingEntry(index, 0, values=zero_info)
            result.AddEntry(index, value=[])
            for sub in range(1, max_subindex + 1):
                if sub in subindexes:
                    subfields = subindexes[sub]
                    info = _subinfo(subfields, f"{index:04X}sub{sub:X}")
                    value = _entry_value(subfields, info["type"])
                else:
                    info = {"name": "Compatibility Entry", "type": 5, "access": "rw", "pdo": False}
                    value = 0
                result.AddMappingEntry(index, sub, values=info)
                result.AddEntry(index, sub, value)
            result.DCFSubindexZero[index] = (
                _entry_value(subzero, zero_info["type"])
                if subzero.get("PARAMETERVALUE") or subzero.get("DEFAULTVALUE") else max_subindex)
        result.DCFSource = content
        result.DCFOriginalValues = copy.deepcopy(result.Dictionary)
        result.DCFOriginalMappings = copy.deepcopy(result.UserMapping)
        result.DCFOriginalSubindexZero = result.DCFSubindexZero.copy()
        result.DCFOriginalNodeInfos = (result.GetNodeID(), result.GetNodeName(), result.GetNodeDescription())
        return result
    except (OSError, UnicodeError, ValueError, KeyError) as exc:
        return f"Unable to import DCF file\n{exc}"


def _format_value(value):
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, bytes):
        if value:
            raise ValueError("Exporting binary DOMAIN values to DCF is not supported")
        return ""
    text = str(value)
    if text.startswith('"$NODEID') and text.endswith('"'):
        text = text[1:-1]
    if any(char in text for char in "\r\n;"):
        raise ValueError("DCF values cannot contain newlines or semicolons")
    return text


def _update_fields(text, changes):
    lines = text.splitlines(keepends=True)
    pending = dict(changes)
    output = [lines[0]]
    for line in lines[1:]:
        match = re.match(r"^(\s*)([^;=\s]+)(\s*=)([^\r\n]*)(\r?\n)?$", line)
        key = match.group(2).upper() if match else None
        if key in pending:
            value = pending.pop(key)
            if value is not None:
                comment = re.search(r"\s*;.*$", match.group(4))
                suffix = comment.group() if comment else ""
                output.append(f"{match.group(1)}{match.group(2)}{match.group(3)}{value}{suffix}{match.group(5) or chr(10)}")
        else:
            output.append(line)
    for key, value in pending.items():
        if value is not None:
            if output and not output[-1].endswith(("\n", "\r")):
                output[-1] += "\n"
            output.append(f"{key}={value}\n")
    return "".join(output)


def _subfields(info, value):
    fields = {"PARAMETERNAME": _format_value(info["name"]), "OBJECTTYPE": "0x7",
              "DATATYPE": f"0x{info['type']:04X}", "ACCESSTYPE": info["access"],
              "PDOMAPPING": str(int(info["pdo"])), "PARAMETERVALUE": _format_value(value)}
    if "default" in info:
        fields["DEFAULTVALUE"] = _format_value(info["default"])
    return fields


def _new_section(name, fields):
    return f"\n[{name}]\n" + "".join(f"{key}={value}\n" for key, value in fields.items())


def GenerateDCFFile(filepath, current):
    try:
        if current is None:
            raise ValueError("No current node")
        source = getattr(current, "DCFSource", "")
        if not source:
            source = _new_section("FileInfo", {"FileName": os.path.basename(filepath),
                                              "EDSVersion": "4.0",
                                              "Description": _format_value(current.GetNodeDescription())})
            source += _new_section("DeviceInfo", {"ProductName": _format_value(current.GetNodeName())})
            source += _new_section("DeviceComissioning", {"NodeID": str(current.GetNodeID()),
                                                         "NodeName": _format_value(current.GetNodeName())})
        sections = _sections(source)
        original_values = getattr(current, "DCFOriginalValues", {})
        original_mappings = getattr(current, "DCFOriginalMappings", {})
        original_zero = getattr(current, "DCFOriginalSubindexZero", {})
        current_zero = getattr(current, "DCFSubindexZero", {})
        indexes = set(current.Dictionary)
        changed = {index for index in indexes | set(original_values)
                   if current.Dictionary.get(index) != original_values.get(index)
                   or current.UserMapping.get(index) != original_mappings.get(index)
                   or current_zero.get(index) != original_zero.get(index)}
        existing = {}
        for name, text in sections:
            match = OBJECT.fullmatch(name)
            if match:
                existing[(int(match.group(1), 16), int(match.group(2), 16) if match.group(2) else None,
                          match.group(3).lower() if match.group(3) else None)] = text

        replacements = {}
        value_only = {}
        value_sections = {}
        for index in changed & indexes:
            original = original_values.get(index)
            current_value = current.Dictionary[index]
            same_mapping = current.UserMapping.get(index) == original_mappings.get(index)
            same_shape = (isinstance(current_value, list) and isinstance(original, list)
                          and len(current_value) == len(original))
            unchanged_shape = same_shape or (
                not isinstance(current_value, list) and not isinstance(original, list))
            compact_zero_changed = (same_shape and current_zero.get(index) != original_zero.get(index)
                                    and "COMPACTSUBOBJ" in _fields(existing[(index, None, None)]))
            if same_mapping and index in original_values and unchanged_shape and not compact_zero_changed:
                value_only[index] = True
                base = existing[(index, None, None)]
                if same_shape and "COMPACTSUBOBJ" in _fields(base):
                    changes = {str(sub): _format_value(value)
                               for sub, (old, value) in enumerate(zip(original, current_value), 1)
                               if old != value}
                    key = (index, None, "value")
                    text = existing.get(key, f"[{index:04X}Value]\nNrOfEntries={len(current_value)}\n")
                    value_sections[key] = _update_fields(text, changes)
                elif same_shape:
                    if current_zero.get(index) != original_zero.get(index):
                        key = (index, 0, None)
                        text = existing.get(key)
                        if text is None:
                            text = _new_section(f"{index:04X}sub0", _subfields(
                                current.GetSubentryInfos(index, 0), current.GetEntry(index, 0))).lstrip("\n")
                        value_sections[key] = _update_fields(
                            text, {"PARAMETERVALUE": _format_value(current.GetEntry(index, 0))})
                    for sub, (old, value) in enumerate(zip(original, current_value), 1):
                        if old != value:
                            key = (index, sub, None)
                            text = existing.get(key)
                            if text is None:
                                text = _new_section(f"{index:04X}sub{sub:X}",
                                                    _subfields(current.GetSubentryInfos(index, sub), value)).lstrip("\n")
                            value_sections[key] = _update_fields(text, {"PARAMETERVALUE": _format_value(value)})
                else:
                    value_sections[(index, None, None)] = _update_fields(
                        base, {"PARAMETERVALUE": _format_value(current_value)})
                continue
            values = current.GetEntry(index, compute=False)
            info = current.GetEntryInfos(index)
            base = existing.get((index, None, None), f"\n[{index:04X}]\n")
            if not isinstance(values, list):
                fields = _subfields(current.GetSubentryInfos(index, 0), values)
                replacements[index] = _update_fields(base.lstrip("\n"), fields)
            else:
                fields = {"PARAMETERNAME": _format_value(info["name"]), "OBJECTTYPE": "0x9",
                          "SUBNUMBER": str(len(values)), "COMPACTSUBOBJ": None}
                base_fields = _fields(base.lstrip("\n"))
                if "COMPACTSUBOBJ" in base_fields:
                    fields.update({key: None for key in ("DATATYPE", "ACCESSTYPE", "PDOMAPPING",
                                                          "DEFAULTVALUE", "PARAMETERVALUE")})
                pieces = [_update_fields(base.lstrip("\n"), fields)]
                for sub, value in enumerate(values):
                    subinfo = current.GetSubentryInfos(index, sub)
                    if subinfo["name"] == "Compatibility Entry":
                        continue
                    old = existing.get((index, sub, None), f"\n[{index:04X}sub{sub:X}]\n")
                    pieces.append(_update_fields(old.lstrip("\n"), _subfields(subinfo, value)))
                replacements[index] = "\n".join(piece.rstrip("\r\n") for piece in pieces) + "\n"

        added_or_removed = indexes != set(original_values)
        lists = {"MANDATORYOBJECTS": [], "OPTIONALOBJECTS": [], "MANUFACTUREROBJECTS": []}
        if added_or_removed:
            old_categories = {}
            for name, text in sections:
                if name.upper() in lists:
                    for key, value in _fields(text).items():
                        if key.isdigit():
                            old_categories[_number(value)] = name.upper()
            for index in sorted(indexes):
                info = current.GetEntryInfos(index)
                category = old_categories.get(index)
                if category is None:
                    category = ("MANUFACTUREROBJECTS" if 0x2000 <= index <= 0x5FFF
                                else "MANDATORYOBJECTS" if info.get("need") else "OPTIONALOBJECTS")
                lists[category].append(index)
        emitted = set()
        original_infos = getattr(current, "DCFOriginalNodeInfos",
                                 (current.GetNodeID(), current.GetNodeName(), current.GetNodeDescription()))
        commissioning_changes = {}
        if current.GetNodeID() != original_infos[0]:
            commissioning_changes["NODEID"] = str(current.GetNodeID())
        if current.GetNodeName() != original_infos[1]:
            commissioning_changes["NODENAME"] = _format_value(current.GetNodeName())
        description_changed = current.GetNodeDescription() != original_infos[2]
        output = [source[:SECTION.search(source).start()] if SECTION.search(source) else ""]
        for name, text in sections:
            if name.upper() in ("DEVICECOMISSIONING", "DEVICECOMMISSIONING") and commissioning_changes:
                text = _update_fields(text, commissioning_changes)
                commissioning_changes = {}
            if name.upper() == "FILEINFO" and description_changed:
                text = _update_fields(text, {"DESCRIPTION": _format_value(current.GetNodeDescription())})
                description_changed = False
            match = OBJECT.fullmatch(name)
            if match:
                index = int(match.group(1), 16)
                key = (index, int(match.group(2), 16) if match.group(2) else None,
                       match.group(3).lower() if match.group(3) else None)
                if key in value_sections:
                    output.append(value_sections.pop(key))
                    continue
                if index in value_only:
                    output.append(text)
                    continue
                if index in changed:
                    if index in replacements and index not in emitted:
                        output.append(replacements[index])
                        emitted.add(index)
                    continue
            if added_or_removed and name.upper() in lists:
                entries = lists.pop(name.upper())
                lines = text.splitlines(keepends=True)
                kept = [line for line in lines[1:]
                        if not re.match(r"^\s*(?:SupportedObjects|\d+)\s*=", line, re.I)]
                text = lines[0] + f"SupportedObjects={len(entries)}\n"
                text += "".join(f"{i}=0x{index:04X}\n" for i, index in enumerate(entries, 1))
                text += "".join(kept)
            output.append(text)
        for index in sorted(set(replacements) - emitted):
            output.append("\n" + replacements[index])
        for text in value_sections.values():
            output.append("\n" + text)
        if commissioning_changes:
            output.append(_new_section("DeviceComissioning", commissioning_changes))
        if description_changed:
            output.append(_new_section("FileInfo", {"Description": _format_value(current.GetNodeDescription())}))
        if added_or_removed:
            for name, entries in lists.items():
                output.append(_new_section(name, {"SupportedObjects": str(len(entries)),
                                                  **{str(i): f"0x{index:04X}" for i, index in enumerate(entries, 1)}}))
        content = "".join(output)
        with open(filepath, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
        return None
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        return f"Unable to export DCF file\n{exc}"
