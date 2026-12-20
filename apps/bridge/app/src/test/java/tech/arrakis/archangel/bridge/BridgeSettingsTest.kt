package tech.arrakis.archangel.bridge

import org.junit.Assert.assertEquals
import org.junit.Test

class BridgeSettingsTest {
    private val local = Relay("ws://localhost:8080/ws/device", "dev-token")
    private val defaults = BridgeSettings(Mode.Dev, local, Relay("", ""), "pixel-6")

    @Test
    fun `each mode keeps its own relay`() {
        val cloud = Relay("wss://relay.example/ws/device", "prod-token")
        val settings = defaults.copy(mode = Mode.Prod).withRelay(cloud)

        assertEquals(Config(cloud.url, cloud.token, "pixel-6"), settings.config)
        assertEquals(Config(local.url, local.token, "pixel-6"), settings.copy(mode = Mode.Dev).config)
    }

    @Test
    fun `round-trips`() {
        assertEquals(defaults, BridgeSettings.decode(BridgeJson.encodeToString(defaults), defaults))
    }

    @Test
    fun `unreadable settings are the defaults`() {
        assertEquals(defaults, BridgeSettings.decode("not json", defaults))
        assertEquals(defaults, BridgeSettings.decode("""{"mode":"Dev"}""", defaults))
    }
}
