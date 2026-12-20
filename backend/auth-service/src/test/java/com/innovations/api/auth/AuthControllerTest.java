package com.innovations.api.auth;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.innovations.api.dto.LoginRequest;
import com.innovations.api.dto.RefreshRequest;
import com.innovations.api.dto.TokenPair;
import com.innovations.api.exceptions.UnauthorizedException;
import com.innovations.api.security.JwtProperties;
import com.innovations.api.security.JwtService;
import java.util.HashMap;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.mockito.junit.jupiter.MockitoSettings;
import org.mockito.quality.Strictness;
import org.springframework.security.crypto.password.PasswordEncoder;

@ExtendWith(MockitoExtension.class)
@MockitoSettings(strictness = Strictness.LENIENT)
class AuthControllerTest {

    @Mock UserRepository users;
    @Mock RefreshTokenRepository refreshTokens;
    @Mock PasswordEncoder encoder;

    private final Map<UUID, RefreshTokenEntity> store = new HashMap<>();
    private JwtService jwt;
    private AuthController controller;
    private UserEntity user;

    @BeforeEach
    void setUp() {
        JwtProperties props = new JwtProperties("01234567890123456789012345678901", "innovations-api", 900, 3600);
        jwt = new JwtService(props);
        controller = new AuthController(users, refreshTokens, encoder, jwt, props);

        user = new UserEntity();
        user.setId(UUID.randomUUID());
        user.setUsername("alice");
        user.setRole("DEVELOPER");
        user.setActive(true);
        user.setPasswordHash("hash");
        when(users.findByUsername("alice")).thenReturn(Optional.of(user));
        when(users.findById(user.getId())).thenReturn(Optional.of(user));
        when(encoder.matches("pw", "hash")).thenReturn(true);

        // In-memory refresh-token table.
        when(refreshTokens.save(any())).thenAnswer(inv -> {
            RefreshTokenEntity t = inv.getArgument(0);
            store.put(t.getJti(), t);
            return t;
        });
        when(refreshTokens.findById(any())).thenAnswer(inv -> Optional.ofNullable(store.get(inv.<UUID>getArgument(0))));
        when(refreshTokens.revokeAllForUser(eq(user.getId()), any())).thenAnswer(inv -> {
            int n = 0;
            for (RefreshTokenEntity t : store.values()) {
                if (!t.isRevoked()) { t.revoke(inv.getArgument(1), null); n++; }
            }
            return n;
        });
    }

    private TokenPair login() {
        return controller.login(new LoginRequest("alice", "pw"));
    }

    @Test
    void loginRecordsRefreshToken() {
        TokenPair pair = login();
        UUID jti = UUID.fromString(jwt.parse(pair.refreshToken()).getId());
        assertTrue(store.containsKey(jti));
        assertEquals(user.getId(), store.get(jti).getUserId());
    }

    @Test
    void refreshRotatesAndOldTokenCannotBeReused() {
        TokenPair first = login();
        TokenPair second = controller.refresh(new RefreshRequest(first.refreshToken()));
        assertNotEquals(first.refreshToken(), second.refreshToken());

        UUID oldJti = UUID.fromString(jwt.parse(first.refreshToken()).getId());
        UUID newJti = UUID.fromString(jwt.parse(second.refreshToken()).getId());
        assertTrue(store.get(oldJti).isRevoked());
        assertEquals(newJti, store.get(oldJti).getReplacedBy());

        // Replaying the rotated-out token is treated as theft: everything is revoked.
        assertThrows(UnauthorizedException.class, () -> controller.refresh(new RefreshRequest(first.refreshToken())));
        assertTrue(store.get(newJti).isRevoked());
        assertThrows(UnauthorizedException.class, () -> controller.refresh(new RefreshRequest(second.refreshToken())));
    }

    @Test
    void logoutRevokesTokenAndIsIdempotent() {
        TokenPair pair = login();
        controller.logout(new RefreshRequest(pair.refreshToken()));
        controller.logout(new RefreshRequest(pair.refreshToken()));
        controller.logout(new RefreshRequest("garbage"));
        assertThrows(UnauthorizedException.class, () -> controller.refresh(new RefreshRequest(pair.refreshToken())));
    }

    @Test
    void accessTokenCannotBeUsedToRefresh() {
        TokenPair pair = login();
        assertThrows(UnauthorizedException.class, () -> controller.refresh(new RefreshRequest(pair.accessToken())));
        verify(refreshTokens, never()).revokeAllForUser(any(), any());
    }

    @Test
    void untrackedTokenIsRejected() {
        String foreign = jwt.issueRefreshToken(user.getId(), "alice", UUID.randomUUID());
        assertThrows(UnauthorizedException.class, () -> controller.refresh(new RefreshRequest(foreign)));
    }
}
