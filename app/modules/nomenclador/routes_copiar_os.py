"""Copiar precios de una obra social a otra: vista previa + aplicar (ver `copiar_os`)."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.auth.scopes import Scope
from app.db.database import get_db
from app.modules.nomenclador import copiar_os
from app.modules.nomenclador.schemas_copiar_os import (
    CopiarOSAplicarIn,
    CopiarOSIn,
    CopiarOSPreviaOut,
    CopiarOSResultadoOut,
)

router = APIRouter()


@router.post("/copiar_os/previsualizar", response_model=CopiarOSPreviaOut)
async def previsualizar_copia(body: CopiarOSIn, db: AsyncSession = Depends(get_db)):
    """Qué se crearía, qué ya existe en el destino y qué se omite. No escribe."""
    return await copiar_os.previsualizar(db, body)


@router.post("/copiar_os/aplicar", response_model=CopiarOSResultadoOut)
async def aplicar_copia(
    body: CopiarOSAplicarIn,
    user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Copia. Los conflictos solo se pisan si vienen en `sobrescribir`. Cada bloque es
    independiente: uno que falla viene en `estado: error` y los demás quedan."""
    # Habilitar la documentación digital es editar la obra social: pide ese permiso.
    if body.habilitar_documentacion and Scope.CATALOGO_EDITAR not in (user.get("scopes") or []):
        raise HTTPException(403, "No tenés permiso para habilitar la documentación digital de una obra social")
    try:
        out = await copiar_os.aplicar(db, body, str(user.get("nro_socio", "")) or None)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return out
