# Inhouses

Cog independiente para colas y partidas internas de League of Legends. El
grupo de jugadores es `/inhouse`: usa `list` para localizar una cola, sus
botones para elegir posiciones y dúo, `active` para localizar tu partida,
`profile` para tu MMR y `ranking` para la clasificación.
En el lobby privado, los botones **Mi perfil**, **Clasificación** y **Mi
historial** muestran la información en privado a cada participante. El perfil
y la clasificación utilizan el ámbito competitivo guardado para esa partida.

La administración utiliza comandos de prefijo: `[p]inhouseset setup Nombre`
crea una cola en el canal actual y `[p]help inhouseset` muestra los comandos
de configuración, moderación y recuperación disponibles.

`[p]inhouseset manage` abre el panel general y `[p]inhouseset manage ID` abre
una cola concreta. También puedes usar `[p]inhouseset configure ID`,
`[p]inhouseset open ID` y `[p]inhouseset close ID`. El cierre cancela las
confirmaciones pendientes, pero conserva las partidas iniciadas. Las acciones
del panel de apertura y cierre solicitan confirmación; si otro administrador
ya cambió el estado, debes actualizar el panel.
Los paneles administrativos son temporales: después de caducar o reiniciar el
cog, vuelve a abrirlos con `manage`. La configuración y los paneles públicos
persisten; la restauración de Discord debe comprobarse en una instancia real.

El **tiempo para confirmar una partida** es el plazo que tienen los jugadores
para aceptar tras formarse una partida. No determina cuánto permanece abierta
la cola. El panel ofrece valores rápidos y un valor personalizado de 30 a
1800 segundos, que requiere confirmación antes de guardarse.

`[p]inhouseset wizard` abre un asistente para crear una cola. El botón
**Administrar** del panel de cola permite configurar su apertura, clasificación,
modo de prueba, confirmación, dúos, Fill, multirrol, límites de MMR y horario.
También permite retirar a una persona que espera o tiene una confirmación
pendiente; las partidas ya iniciadas conservan su alineación.

En el resumen del asistente puedes activar o desactivar dúos, Fill y posición
secundaria antes de crear la cola. Las reglas de MMR y el horario se configuran
después desde el panel de administración.

El botón **Suspender cola** pausa nuevas inscripciones, invitaciones y
emparejamientos, sin expulsar a quienes esperan. Una confirmación ya iniciada
puede terminar. Al reanudar, el emparejamiento vuelve a intentarse si la cola
está abierta y dentro de horario. Cerrar y suspender son ajustes separados.

**Información del lobby** permite guardar por cola un recordatorio de hasta
400 caracteres. Cada reserva conserva las instrucciones vigentes al formarse;
cambiarlas después solo afecta a las siguientes partidas. El texto se muestra
en el lobby sin activar menciones. Déjalo vacío para desactivarlo.

**Roles de Discord** permite exigir un rol para toda la cola (`queue`) o para
una posición. Selecciona el destino y un rol del servidor en el panel; usa
**Quitar requisito** para retirar la restricción seleccionada. Se
comprueban los roles al entrar o cambiar preferencias; cambiar una restricción
no expulsa a quienes ya esperan. Fill exige cumplir las restricciones de todas
las posiciones. Las confirmaciones iniciadas mantienen sus participantes.

Los límites de MMR se comprueban al entrar o cambiar de posición y utilizan
el ámbito de clasificación de la cola. Los jugadores que ya esperan no se
retiran automáticamente al cambiar el límite. El modo de prueba requiere diez
personas y no modifica el MMR competitivo.

El horario acepta días del 1 (lunes) al 7 (domingo), una franja `HH:MM` y una
zona horaria IANA disponible en el servidor, por ejemplo `Europe/Madrid`.
Puede cruzar medianoche: los días seleccionados indican cuándo empieza la
franja. Fuera de horario se conservan los jugadores que esperan, pero se
bloquean nuevas inscripciones y emparejamientos. Las confirmaciones que ya
habían comenzado pueden terminar. El estado visual se actualiza al cambiar el
horario y, posteriormente, mediante la recuperación periódica del cog; la
validación del servidor se aplica inmediatamente. Para quitar la restricción,
deja vacíos todos los campos del horario.

## Temporadas

`[p]inhouseset season_start Nombre` inicia una temporada por servidor y
`[p]inhouseset season_end` solicita confirmación para cerrarla. El MMR se
conserva: no hay reinicio automático ni se asignan partidas antiguas. Cada
partida competitiva se vincula a la temporada activa al iniciar; las partidas
de prueba quedan excluidas. Una partida que ya estaba en curso sigue contando
si se confirma después del cierre. Las correcciones o anulaciones actualizan
la clasificación sin cambiar las alineaciones ni los resultados posteriores.

Los jugadores pueden consultar la temporada desde el centro de Inhouses o con
`/inhouse season`; `/inhouse seasons` muestra las temporadas existentes.
La clasificación muestra el MMR alcanzado en la última partida de la temporada
en el ámbito solicitado, junto con victorias y derrotas de esa temporada.

## Voz opcional

La voz está desactivada por defecto. Un administrador puede configurar una
categoría y una sala de espera opcional con `[p]inhouseset voice <categoría>
[sala_espera]`; `[p]inhouseset voiceoff` desactiva la creación para nuevas
partidas. El bot necesita el intent de estados de voz y permisos para gestionar
canales y, si se utiliza sala de espera, mover miembros. No se crean salas para
partidas de prueba ni para partidas iniciadas antes de activar la integración.

Al comenzar una partida se crean dos canales con permisos para sus equipos. Los
administradores de Discord conservan los accesos que les concede la plataforma.
Solo se mueve automáticamente a los jugadores que estén en la sala de espera
configurada. Al finalizar se intenta devolverlos a ella y eliminar únicamente
las salas registradas que estén vacías y sigan en su categoría con su nombre
original. Un fallo de voz no impide jugar ni registrar el resultado.

`[p]inhouseset voicestatus` muestra creaciones que Discord no confirmó. No se
reintentan automáticamente, porque la petición podría haber creado una sala.
Si la sala existe, un administrador puede verificarla y vincularla con
`[p]inhouseset voicebind <partida> <a|b> <canal>`; se comprueban nombre,
categoría y permisos. Si no puede verificarse una creación incierta, permanece
pendiente de revisión y puede impedir completar la eliminación de datos del
jugador afectado: no se considera revocado un acceso que no se pudo comprobar.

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
