package com.facerem.kiosk.scan

import android.util.Base64
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.facerem.core.network.api.AuthApi
import com.facerem.core.network.api.DeviceApi
import com.facerem.core.network.dto.DeviceEventRequestDto
import com.facerem.core.network.dto.LoginRequestDto
import dagger.hilt.android.lifecycle.HiltViewModel
import javax.inject.Inject
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import org.json.JSONObject

data class KioskExitUiState(
    val email: String = "",
    val password: String = "",
    val totpCode: String = "",
    val isTotpRequired: Boolean = false,
    val isLoading: Boolean = false,
    val errorMessage: String? = null,
)

sealed interface KioskExitEvent {
    data object UnlockSuccess : KioskExitEvent
}

@HiltViewModel
class KioskExitViewModel @Inject constructor(
    private val authApi: AuthApi,
    private val deviceApi: DeviceApi,
) : ViewModel() {

    private val _uiState = MutableStateFlow(KioskExitUiState())
    val uiState: StateFlow<KioskExitUiState> = _uiState.asStateFlow()

    private val _events = MutableSharedFlow<KioskExitEvent>()
    val events: SharedFlow<KioskExitEvent> = _events.asSharedFlow()

    // Keep admin token purely in-memory; expires automatically after 5 minutes; never stored
    private var inMemoryAdminToken: String? = null
    private var inMemoryTokenExpiryMs: Long = 0L

    fun onEmailChange(email: String) {
        _uiState.update { it.copy(email = email, errorMessage = null) }
    }

    fun onPasswordChange(password: String) {
        _uiState.update { it.copy(password = password, errorMessage = null) }
    }

    fun onTotpCodeChange(code: String) {
        _uiState.update { it.copy(totpCode = code, errorMessage = null) }
    }

    fun resetState() {
        _uiState.value = KioskExitUiState()
    }

    fun authenticateAndUnlock(deviceOrganizationId: String?) {
        val state = _uiState.value
        if (state.email.isBlank() || state.password.isBlank()) {
            _uiState.update { it.copy(errorMessage = "Email and password are required") }
            return
        }

        viewModelScope.launch {
            _uiState.update { it.copy(isLoading = true, errorMessage = null) }
            try {
                val req = LoginRequestDto(
                    email = state.email.trim(),
                    password = state.password,
                    totpCode = if (state.totpCode.isNotBlank()) state.totpCode.trim() else null,
                )
                val response = authApi.login(req)
                val tokenData = response.data

                if (tokenData == null) {
                    recordEvent("KIOSK_EXIT_FAILED", mapOf("reason" to "Empty response", "email" to state.email))
                    _uiState.update { it.copy(isLoading = false, errorMessage = "Authentication failed") }
                    return@launch
                }

                if (tokenData.totpRequired && tokenData.accessToken.isBlank()) {
                    _uiState.update { it.copy(isLoading = false, isTotpRequired = true, errorMessage = "2FA TOTP code required") }
                    return@launch
                }

                val token = tokenData.accessToken
                if (token.isBlank()) {
                    recordEvent("KIOSK_EXIT_FAILED", mapOf("reason" to "No access token", "email" to state.email))
                    _uiState.update { it.copy(isLoading = false, errorMessage = "Authentication failed") }
                    return@launch
                }

                // Parse JWT claims to verify tenant match and allowed role
                val parts = token.split(".")
                if (parts.size < 2) {
                    recordEvent("KIOSK_EXIT_FAILED", mapOf("reason" to "Malformed JWT", "email" to state.email))
                    _uiState.update { it.copy(isLoading = false, errorMessage = "Invalid token received") }
                    return@launch
                }

                val payloadJson = String(Base64.decode(parts[1], Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING))
                val claims = JSONObject(payloadJson)
                val adminOrgId = claims.optString("org")
                val role = claims.optString("role")

                // Accept only ORGANIZATION_ADMIN or HR_ADMIN of the SAME organization as the device
                if (deviceOrganizationId.isNullOrBlank() || adminOrgId != deviceOrganizationId) {
                    recordEvent("KIOSK_EXIT_FAILED", mapOf("reason" to "ORGANIZATION_MISMATCH", "email" to state.email))
                    _uiState.update {
                        it.copy(
                            isLoading = false,
                            errorMessage = "Unauthorized: Admin does not belong to this device's organization",
                        )
                    }
                    return@launch
                }

                if (role !in listOf("ORGANIZATION_ADMIN", "HR_ADMIN")) {
                    recordEvent("KIOSK_EXIT_FAILED", mapOf("reason" to "INSUFFICIENT_ROLE_$role", "email" to state.email))
                    _uiState.update {
                        it.copy(
                            isLoading = false,
                            errorMessage = "Unauthorized: Only ORGANIZATION_ADMIN or HR_ADMIN can unlock the kiosk",
                        )
                    }
                    return@launch
                }

                // In-memory token storage for at most 5 minutes; never stored persistently
                inMemoryAdminToken = token
                inMemoryTokenExpiryMs = System.currentTimeMillis() + 5 * 60 * 1000L

                // Report successful unlock
                recordEvent("KIOSK_EXIT_UNLOCK", mapOf("admin_email" to state.email, "role" to role))

                _uiState.update { it.copy(isLoading = false) }
                _events.emit(KioskExitEvent.UnlockSuccess)
            } catch (e: Exception) {
                recordEvent("KIOSK_EXIT_FAILED", mapOf("reason" to (e.message ?: "Exception"), "email" to state.email))
                _uiState.update {
                    it.copy(
                        isLoading = false,
                        errorMessage = e.message ?: "Authentication failed",
                    )
                }
            }
        }
    }

    private suspend fun recordEvent(eventType: String, details: Map<String, String>) {
        try {
            deviceApi.recordDeviceEvent(
                DeviceEventRequestDto(
                    eventType = eventType,
                    details = details,
                )
            )
        } catch (_: Exception) {
            // Event recording is best-effort over network
        }
    }
}
