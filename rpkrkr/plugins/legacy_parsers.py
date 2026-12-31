"""KiriKiri 2 line, CSV and XML plugins."""

import re
from xml.parsers import expat

from . import PythonPlugin
from ..utils.text import decode_text
from .tjs import NULL, NativeClass, NativeFunction, TjsArray, TjsObject, TjsRuntimeError, to_int, to_str


def require(args, count, name):
    if len(args) < count:
        raise TjsRuntimeError("%s requires %d argument(s)" % (name, count))


def read_storage(context, name):
    try:
        return context.storage.storage_read(context.storage.find_storage(name) or name)
    except (OSError, ValueError, KeyError) as error:
        raise TjsRuntimeError("cannot open : " + name) from error


def _read_text(context, args):
    name = to_str(args[0])
    data = read_storage(context, name)
    encoding = "utf-8" if len(args) > 1 and to_int(args[1]) else getattr(context.storage, "text_encoding", "auto")
    try:
        return decode_text(data, encoding).text
    except (LookupError, UnicodeError) as error:
        raise TjsRuntimeError("cannot decode : " + name) from error


def _target(args):
    if not args or args[0] in (None, NULL):
        return None
    if not isinstance(args[0], TjsObject):
        raise TjsRuntimeError("Parser callback target must be an object")
    return args[0]


_LINE_END = re.compile(r"\r\n|[\r\n]")


def _lines(text):
    start = 0
    for end in _LINE_END.finditer(text):
        yield text[start:end.start()]
        start = end.end()
    if start < len(text):
        yield text[start:]


def _csv_rows(text, separator, newline):
    source = _lines(text)
    for line in source:
        row = []
        if line:
            start = 0
            while True:
                parts = []
                if line[start:start + 1] == '"':
                    start += 1
                    while True:
                        quote = line.find('"', start)
                        if quote < 0:
                            parts.extend((line[start:], newline))
                            line = next(source, None)
                            start = 0
                            if line is None:
                                line = ""
                                break
                            continue
                        parts.append(line[start:quote])
                        start = quote + 1
                        if line[start:start + 1] != '"':
                            break
                        parts.append('"')
                        start += 1
                end = line.find(separator, start)
                if end < 0:
                    parts.append(line[start:])
                    row.append("".join(parts))
                    break
                parts.append(line[start:end])
                row.append("".join(parts))
                start = end + 1
        yield TjsArray(row)


def _install_rows(context, name, csv=False):
    cls = NativeClass(name, strict_member_reads=True)
    tjs = context.tjs

    def construct(this, args):
        if csv and args and args[0] is None:
            raise TjsRuntimeError("CSVParser callback target must be an object or null")
        separator = chr(to_int(args[1]) & 0xffff) if csv and len(args) > 1 else ","
        newline = to_str(args[2]) if csv and len(args) > 2 else "\r\n"
        this.set("_parser_state", [_target(args), separator, newline, iter(()), 0])

    def initialize(this, text):
        state = this.get("_parser_state")
        state[3] = _csv_rows(text, state[1], state[2]) if csv else _lines(text)
        state[4] = 0

    def init(this, args):
        require(args, 1, name + ".init")
        initialize(this, to_str(args[0]))

    def init_storage(this, args):
        require(args, 1, name + ".initStorage")
        this.get("_parser_state")[3] = iter(())
        text = "" if context.storage.host_storage_unavailable(args[0]) else _read_text(context, args)
        initialize(this, text)

    def next_line(this, args):
        state = this.get("_parser_state")
        row = next(state[3], None)
        if row is not None:
            state[4] += 1
        return row

    def parse(this, args, initializer=init):
        if args:
            initializer(this, args)
        state = this.get("_parser_state")
        target = state[0] if state[0] is not None else this
        method = tjs.get_member(target, "doLine", ignore_property=True)
        if method is not None:
            while (row := next_line(this, ())) is not None:
                tjs.call_function(method, target, [row, state[4]], result_required=False)

    methods = {name: construct, "finalize": lambda this, args: None, "init": init,
               "initStorage": init_storage, "getNextLine": next_line, "parse": parse,
               "parseStorage": lambda this, args: parse(this, args, init_storage)}
    cls.methods.update((key, NativeFunction(key, value)) for key, value in methods.items())
    cls.properties["currentLineNumber"] = (NativeFunction("currentLineNumber", lambda t, a: t.get("_parser_state")[4]), None)
    context.export(name, cls)


def install_line(context):
    _install_rows(context, "LineParser")


def install_csv(context):
    _install_rows(context, "CSVParser", csv=True)


def install_xml(context):
    cls = NativeClass("XMLParser", strict_member_reads=True)
    tjs = context.tjs
    handlers = {
        "StartElementHandler": "startElement", "EndElementHandler": "endElement",
        "CharacterDataHandler": "characterData", "ProcessingInstructionHandler": "processingInstruction",
        "CommentHandler": "comment", "StartCdataSectionHandler": "startCdataSection",
        "EndCdataSectionHandler": "endCdataSection", "DefaultHandler": "defaultHandler",
        "DefaultHandlerExpand": "defaultHandlerExpand",
    }

    def construct(this, args):
        this.set("_xml_target", _target(args))
        this.set("_xml_state", [expat.ParserCreate(), 0])

    def parse(this, args, storage=False):
        require(args, 1, "XMLParser.parseStorage" if storage else "XMLParser.parse")
        source = to_str(args[0])
        if storage and context.storage.host_storage_unavailable(source):
            this.set("_xml_state", [expat.ParserCreate(), 0])
            return 0
        data = read_storage(context, source) if storage else source.encode("utf-8", "replace")
        parser = expat.ParserCreate("UTF-8")
        state = [parser, 0]
        this.set("_xml_state", state)
        target = this.get("_xml_target")
        if target is None:
            target = this
        literal_cdata = False

        def event(name, values):
            state[1] = _xml_event_length(name, values, data, parser.CurrentByteIndex, literal_cdata)
            if name == "startElement":
                attrs = TjsObject()
                attrs.props.update(values[1])
                values = (values[0], attrs)
            method = tjs.get_member(target, name, ignore_property=True)
            if method is not None:
                tjs.call_function(method, target, list(values), result_required=False)

        registered = {name for name in handlers.values()
                      if tjs.get_member(target, name, ignore_property=True) is not None}
        for attr, name in handlers.items():
            if name in registered:
                setattr(parser, attr, lambda *values, name=name: event(name, values))

        default_cdata = next((name for name in ("defaultHandlerExpand", "defaultHandler") if name in registered), None)

        def cdata(start):
            nonlocal literal_cdata
            marker = b"<![CDATA[" if start else b"]]>"
            name = "startCdataSection" if start else "endCdataSection"
            if start:
                literal_cdata = data.startswith(marker, parser.CurrentByteIndex)
            if name in registered:
                event(name, ())
            elif default_cdata is not None:
                event(default_cdata, (marker.decode("ascii"),))
            if not start:
                literal_cdata = False

        parser.StartCdataSectionHandler = lambda: cdata(True)
        parser.EndCdataSectionHandler = lambda: cdata(False)
        try:
            if storage:
                for start in range(0, len(data), 8192):
                    parser.Parse(data[start:start + 8192], False)
                parser.Parse(b"", True)
            else:
                parser.Parse(data, True)
        except expat.ExpatError:
            return 0
        finally:
            state[1] = 0
            # Expat retains callbacks, which close over the script receiver.
            for attr in handlers:
                setattr(parser, attr, None)
        return 1

    methods = {"XMLParser": construct, "finalize": lambda this, args: None, "parse": parse,
               "parseStorage": lambda this, args: parse(this, args, storage=True)}
    cls.methods.update((name, NativeFunction(name, callback)) for name, callback in methods.items())
    properties = {"errorCode": lambda state: state[0].ErrorCode,
                  "errorString": lambda state: expat.ErrorString(state[0].ErrorCode) or "",
                  "currentByteIndex": lambda state: state[0].CurrentByteIndex,
                  "currentLineNumber": lambda state: state[0].CurrentLineNumber,
                  "currentColumnNumber": lambda state: state[0].CurrentColumnNumber,
                  "currentByteCount": lambda state: state[1]}
    for name, get in properties.items():
        cls.properties[name] = (NativeFunction(name, lambda t, a, get=get: get(t.get("_xml_state"))), None)
    context.export("XMLParser", cls)


_XML_TAG = re.compile(rb"<(?:[^>'\"]|'[^']*'|\"[^\"]*\")*>")
_XML_ENDS = {"processingInstruction": b"?>", "comment": b"-->", "startCdataSection": b"[CDATA[",
             "endCdataSection": b"]]>"}


def _xml_event_length(name, args, data, index, literal_cdata=False):
    # Expat attributes every event emitted by an entity to its input reference.
    if not literal_cdata and data[index:index + 1] == b"&":
        pos = data.find(b";", index)
        return pos + 1 - index if pos >= 0 else 0
    if name == "startElement" or (name == "endElement" and data.startswith(b"</", index)):
        match = _XML_TAG.match(data, index)
        return match.end() - index if match else 0
    if name == "endElement":
        return 0
    if name in _XML_ENDS:
        ending = _XML_ENDS[name]
        pos = data.find(ending, index)
        return pos + len(ending) - index if pos >= 0 else 0
    if args[0] == "\n" and data[index:index + 2] == b"\r\n":
        return 2
    return len(args[0].encode("utf-8"))


PLUGINS = (
    PythonPlugin("lineparser.dll", install_line),
    PythonPlugin("csvparser.dll", install_csv),
    PythonPlugin("expat.dll", install_xml),
)
