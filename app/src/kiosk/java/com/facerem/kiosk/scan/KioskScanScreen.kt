package com.facerem.kiosk.scan

import android.app.Activity
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.facerem.core.security.DeviceCredentials
import com.facerem.feature.attendance.presentation.ScanRoute

/**
 * Dedicated attendance scanning screen for the Kiosk flavor.
 * Embeds [ScanRoute] running in locked unattended mode with CameraX, ML Kit,
 * challenge liveness verification, 30-second undo countdown, and PIN fallback.
 * Enforces hardware lock-task screen pinning, back-button interception, and admin exit protection.
 */
@Composable
fun KioskScanScreen(
    credentials: DeviceCredentials?,
    modifier: Modifier = Modifier,
    exitViewModel: KioskExitViewModel = hiltViewModel(),
) {
    val context = LocalContext.current
    val activity = context as? Activity

    // Prevent back button from exiting unattended kiosk
    BackHandler(enabled = true) { /* Consume back navigation */ }

    // Activate lock-task screen pinning when kiosk scan is active
    LaunchedEffect(Unit) {
        try {
            activity?.startLockTask()
        } catch (_: Exception) {
            // Falls back gracefully if lock task is unpermitted or device not managed
        }
    }

    var showUnlockDialog by remember { mutableStateOf(false) }
    val uiState by exitViewModel.uiState.collectAsStateWithLifecycle()

    LaunchedEffect(exitViewModel) {
        exitViewModel.events.collect { event ->
            when (event) {
                is KioskExitEvent.UnlockSuccess -> {
                    showUnlockDialog = false
                    try {
                        activity?.stopLockTask()
                    } catch (_: Exception) {
                        // Ignore failure if already stopped
                    }
                    activity?.finish()
                }
            }
        }
    }

    Box(modifier = modifier.fillMaxSize()) {
        ScanRoute(
            onNavigateUp = { /* Unattended kiosk mode has no back navigation */ },
        )

        // Discreet Admin Exit Target at top right (requires long-press to prevent accidental trigger)
        Box(
            modifier = Modifier
                .align(Alignment.TopEnd)
                .padding(16.dp)
                .pointerInput(Unit) {
                    detectTapGestures(
                        onLongPress = {
                            exitViewModel.resetState()
                            showUnlockDialog = true
                        }
                    )
                }
                .padding(8.dp),
        ) {
            Text(
                text = "Kiosk Mode",
                fontSize = 11.sp,
                color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.3f),
            )
        }

        if (showUnlockDialog) {
            AlertDialog(
                onDismissRequest = {
                    if (!uiState.isLoading) {
                        showUnlockDialog = false
                    }
                },
                title = { Text("Admin Kiosk Unlock", fontWeight = FontWeight.Bold) },
                text = {
                    Column(modifier = Modifier.fillMaxWidth()) {
                        Text(
                            text = "Long-press detected. Sign in with an organization administrator or HR account to exit kiosk mode.",
                            style = MaterialTheme.typography.bodySmall,
                        )
                        Spacer(modifier = Modifier.height(12.dp))

                        OutlinedTextField(
                            value = uiState.email,
                            onValueChange = { exitViewModel.onEmailChange(it) },
                            label = { Text("Admin Email") },
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Email),
                            singleLine = true,
                            enabled = !uiState.isLoading,
                            modifier = Modifier.fillMaxWidth(),
                        )

                        Spacer(modifier = Modifier.height(8.dp))

                        OutlinedTextField(
                            value = uiState.password,
                            onValueChange = { exitViewModel.onPasswordChange(it) },
                            label = { Text("Password") },
                            visualTransformation = PasswordVisualTransformation(),
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                            singleLine = true,
                            enabled = !uiState.isLoading,
                            modifier = Modifier.fillMaxWidth(),
                        )

                        if (uiState.isTotpRequired) {
                            Spacer(modifier = Modifier.height(8.dp))
                            OutlinedTextField(
                                value = uiState.totpCode,
                                onValueChange = { exitViewModel.onTotpCodeChange(it) },
                                label = { Text("2FA TOTP Code") },
                                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
                                singleLine = true,
                                enabled = !uiState.isLoading,
                                modifier = Modifier.fillMaxWidth(),
                            )
                        }

                        uiState.errorMessage?.let { error ->
                            Spacer(modifier = Modifier.height(8.dp))
                            Text(
                                text = error,
                                color = MaterialTheme.colorScheme.error,
                                style = MaterialTheme.typography.bodySmall,
                            )
                        }
                    }
                },
                confirmButton = {
                    Button(
                        onClick = {
                            exitViewModel.authenticateAndUnlock(credentials?.organizationId)
                        },
                        enabled = !uiState.isLoading && uiState.email.isNotBlank() && uiState.password.isNotBlank(),
                    ) {
                        if (uiState.isLoading) {
                            CircularProgressIndicator(
                                modifier = Modifier.size(16.dp),
                                strokeWidth = 2.dp,
                                color = MaterialTheme.colorScheme.onPrimary,
                            )
                        } else {
                            Text("Unlock & Exit")
                        }
                    }
                },
                dismissButton = {
                    TextButton(
                        onClick = { showUnlockDialog = false },
                        enabled = !uiState.isLoading,
                    ) {
                        Text("Cancel")
                    }
                },
            )
        }
    }
}
