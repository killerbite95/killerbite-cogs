# Inhouses

Cog independiente para colas y partidas internas de League of Legends. El
grupo de jugadores es `/inhouse`: usa `list` para localizar una cola, sus
botones para elegir posiciones y dúo, `active` para localizar tu partida,
`profile` para tu MMR y `ranking` para la clasificación.

La administración utiliza comandos de prefijo: `[p]inhouseset setup Nombre`
crea una cola en el canal actual y `[p]help inhouseset` muestra los comandos
de configuración, moderación y recuperación disponibles.

El propietario y el staff deben probar la transición en una instancia aislada
antes de utilizarla con datos reales. **No cargues este cog simultáneamente con
ScrimsLoL:** ambos registran `/inhouse`.

## Transición prevista

1. Detén el bot y conserva una copia conjunta de Red Config y de los datos de
   ScrimsLoL, incluido `identities.sqlite3` y sus archivos auxiliares.
2. Actualiza el repositorio y arranca con ScrimsLoL descargado.
3. Carga `inhouses_lol`. En el primer arranque se copia una instantánea del
   origen a la base propia del cog; el origen no se modifica. Si la migración
   falla, el cog no inicia sus controles ni tareas.
4. Sincroniza los comandos slash con `[p]slash enablecog Inhouses` y
   `[p]slash sync`. Comprueba recuentos, colas, partidas, perfiles y permisos.
5. Mantén ScrimsLoL instalado y descargado para poder volver atrás. Una copia
   antigua no contiene las partidas disputadas después de la transición.

El estado global de NaN se guarda aparte. La migración preserva reservas
heredadas sin copiar imágenes o trabajos de Scrim. El procesamiento de NaN y
ArenCup está desactivado en este hito; los tokens siguen siendo compartidos por
Red y no se copian al nuevo cog. Los límites de solicitudes no garantizan un
tope de créditos.

Las pruebas locales no sustituyen la carga y sincronización reales de Red,
Discord y Dashboard, ni prueban integraciones externas. Consulta
`PLAN_MIGRACION.md` antes de preparar la prueba aislada.
