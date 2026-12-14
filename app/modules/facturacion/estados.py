"""Estados que sacan de circulación a una factura o a una prestación.

Sin imports a propósito: lo usan facturación, exportables, importadores y validaciones.
"""

# `facturacion.estado`, `facturacion.estado_doctor` y `detalle_facturacion.estado`.
ARCHIVADA = "I"
# Sólo `detalle_facturacion.estado`: la eliminó una persona o la rechazó la obra social.
ELIMINADA = "X"
# Prestaciones que no forman parte de ninguna factura vigente.
FUERA_DE_FACTURA = (ELIMINADA, ARCHIVADA)
