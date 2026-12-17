# objdictgen
This repo is from https://github.com/ljessendk/CanFestival, old version have to use python2 to start the UI, this version can use Python3.

Main python file is objdictedit.py, click it to start the editor GUI.

Requirements:
- Python: 3.11.9 or later
- wxPython: Phoenix 4.x (latest wxpython is recommended)

Note: For domain type var, default buffer size is 128 bytes, at GetValidTypeInfos() in gen_cfile.py


## Adaption work
About 3 types work:
1. Syntax modification, py2->py3, like print, try..except, etc..
3. lib gnosis, use pickle to replace, this is used to serialize/de-serialize, big work..
4. WxPython, old->new, some api has changed / missing, need modification

With help of AI, it is more easy.

Note: Old code use gnosis to load/dump .od project, but this lib seems not maintained any more, now replace with pickle, then new .od project not compatible with old .od project.

## Editing DCF files (new function)

Use **Import DCF file** to edit the object dictionary, then **Export to DCF file**
to save the changes. The normal Save command stores the editable project as an
OD file instead. DCF export retains unmodified sections and device-specific
fields where possible; changing the structure of a compact object expands it
into explicit subindexes.

DOMAIN data in imported DCF files is read-only. Existing file references such
as `DownloadFile` are preserved, but binary DOMAIN data cannot be edited or
exported as a new value.

