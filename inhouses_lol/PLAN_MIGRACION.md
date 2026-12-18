# Separación de Inhouses: estado de trabajo

El cog y la migración tienen pruebas aisladas. Aún requieren validación con
Red, Discord y Dashboard reales antes de una transición de producción.

## Alcance identificado

- ScrimsLoL usa el identificador de Red Config `0x5C21A0B1` y el archivo
  `identities.sqlite3` bajo su directorio de datos de cog. La ruta absoluta la
  determina Red en cada instalación.
- Colas, miembros, dúos, reservas y mensajes están en tablas `inhouse_*`;
  reglas, perfiles, movimientos y clasificaciones están en `rating_*`.
- `match_*`, identidades, moderación, ArenCup y NaN son compartidos. Las
  partidas y trabajos relacionados se deben filtrar por servidor y por
  `match_games.mode='inhouse'`; sus IDs, referencias y secuencias deben
  preservarse. Las identidades y suspensiones no registran una modalidad de
  origen y necesitan una política explícita para su selección.
- Las tablas `training_*`, las partidas de Scrim y sus trabajos externos,
  así como las scrims y equipos de Red Config, deben permanecer en el origen.
- Los tokens compartidos de Red siguen usando los servicios globales `nan` y
  `arencup_draft`. No deben copiarse a la nueva base ni a Config por servidor.

## Riesgos que debe resolver la implementación

La política y las reservas de consumo de NaN son globales, pero las reservas
referencian trabajos que pueden pertenecer a Scrims. Excluir esos trabajos sin
trasladar su consumo agregado permitiría superar el límite de solicitudes del
día. Hay que preservar ese cómputo sin copiar imágenes o trabajos de Scrim y
probar la concurrencia, los cobros desconocidos y el cambio de día UTC.

La nueva base y su identificador de Config deben ser independientes. El módulo
`migration.py` traslada el núcleo transaccionalmente y se ejecuta al cargar el
cog después de importar el registro global. El módulo `nan_global.py` conserva
política y reservas agregadas sin copiar capturas; el procesamiento de NaN está
desactivado y todavía no usa este registro para realizar peticiones.

El módulo `migration_inspect.py` solo inspecciona el origen: no crea destino,
no copia registros ni garantiza que una migración sea posible. Rechaza
referencias inválidas, MMR de Scrim y trabajos NaN en curso; sus resultados son
recuentos, no una copia de seguridad.

## Transición prevista, pendiente de implementación y validación

1. Detener la instancia y respaldar conjuntamente Red Config y SQLite.
2. Actualizar el repositorio y arrancar la instancia con ScrimsLoL descargado.
3. Cargar InhousesLoL, ejecutar su migración de forma controlada y comprobar
   recuentos, colas, partidas, MMR, permisos e integridad antes de usarlo.
4. Sincronizar los comandos slash y verificar los controles y mensajes.
5. Mantener ScrimsLoL instalado y descargado para poder volver atrás.

Los dos cogs no deben cargarse a la vez: ambos registrarían `/inhouse`. Un
rollback posterior a nuevas partidas requiere restaurar conjuntamente Config y
SQLite y considerar que esas partidas nuevas no existirán en la copia antigua.
No ejecutes estos pasos hasta que el cog y la migración estén terminados y se
hayan probado en una instancia aislada de Red y Discord.
