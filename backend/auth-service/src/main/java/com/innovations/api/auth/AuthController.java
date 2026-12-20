package com.innovations.api.auth;

import com.innovations.api.dto.LoginRequest;
import com.innovations.api.dto.RefreshRequest;
import com.innovations.api.dto.TokenPair;
import com.innovations.api.exceptions.UnauthorizedException;
import com.innovations.api.security.JwtProperties;
import com.innovations.api.security.JwtService;
import io.jsonwebtoken.Claims;
import io.jsonwebtoken.JwtException;
import jakarta.validation.Valid;
import java.time.OffsetDateTime;
import java.util.List;
import java.util.UUID;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.HttpStatus;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;

/**
 * Login, refresh and logout.
 *
 * <p>Refresh tokens are single-use and tracked by {@code jti}:
 * <ul>
 *   <li>refresh revokes the presented token and issues a new one;</li>
 *   <li>presenting a token that was already revoked means it was copied —
 *       every live refresh token of that user is revoked (reuse detection);</li>
 *   <li>logout revokes the presented token.</li>
 * </ul>
 * Access tokens stay stateless and short-lived (15 min default).
 */
@RestController
@RequestMapping("/auth")
public class AuthController {

    private static final Logger log = LoggerFactory.getLogger(AuthController.class);

    private final UserRepository users;
    private final RefreshTokenRepository refreshTokens;
    private final PasswordEncoder encoder;
    private final JwtService jwt;
    private final JwtProperties props;

    public AuthController(UserRepository users, RefreshTokenRepository refreshTokens,
                          PasswordEncoder encoder, JwtService jwt, JwtProperties props) {
        this.users = users;
        this.refreshTokens = refreshTokens;
        this.encoder = encoder;
        this.jwt = jwt;
        this.props = props;
    }

    @PostMapping("/login")
    @Transactional
    public TokenPair login(@Valid @RequestBody LoginRequest req) {
        UserEntity user = users.findByUsername(req.username())
                .filter(UserEntity::isActive)
                .orElseThrow(() -> new UnauthorizedException("Invalid credentials"));
        if (!encoder.matches(req.password(), user.getPasswordHash())) {
            throw new UnauthorizedException("Invalid credentials");
        }
        return issue(user);
    }

    @PostMapping("/refresh")
    @Transactional(noRollbackFor = UnauthorizedException.class)
    public TokenPair refresh(@Valid @RequestBody RefreshRequest req) {
        Claims claims = parseRefresh(req.refreshToken());
        UUID userId = UUID.fromString(claims.getSubject());
        RefreshTokenEntity stored = refreshTokens.findById(jtiOf(claims))
                .filter(t -> t.getUserId().equals(userId))
                .orElseThrow(() -> new UnauthorizedException("Unknown refresh token"));

        OffsetDateTime now = OffsetDateTime.now();
        if (stored.isRevoked()) {
            // A rotated-out or logged-out token came back: assume theft.
            int n = refreshTokens.revokeAllForUser(userId, now);
            log.warn("Refresh token reuse for user {}; revoked {} live token(s)", userId, n);
            throw new UnauthorizedException("Refresh token has been revoked");
        }

        UserEntity user = users.findById(userId)
                .filter(UserEntity::isActive)
                .orElseThrow(() -> new UnauthorizedException("User no longer active"));
        TokenPair pair = issue(user);
        UUID newJti = jtiOf(jwt.parse(pair.refreshToken()));
        stored.revoke(now, newJti);
        refreshTokens.save(stored);
        return pair;
    }

    @PostMapping("/logout")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    @Transactional
    public void logout(@Valid @RequestBody RefreshRequest req) {
        // Idempotent: an invalid / unknown / already-revoked token is a no-op.
        try {
            Claims claims = parseRefresh(req.refreshToken());
            refreshTokens.findById(jtiOf(claims))
                    .filter(t -> !t.isRevoked())
                    .ifPresent(t -> {
                        t.revoke(OffsetDateTime.now(), null);
                        refreshTokens.save(t);
                    });
        } catch (UnauthorizedException ignored) {
            // nothing to revoke
        }
    }

    private TokenPair issue(UserEntity user) {
        List<String> roles = List.of(user.getRole());
        UUID jti = UUID.randomUUID();
        OffsetDateTime now = OffsetDateTime.now();
        String access = jwt.issueAccessToken(user.getId(), user.getUsername(), roles);
        String refresh = jwt.issueRefreshToken(user.getId(), user.getUsername(), jti);
        refreshTokens.save(new RefreshTokenEntity(jti, user.getId(), now,
                now.plusSeconds(props.refreshTtlSeconds())));
        return TokenPair.bearer(access, refresh, props.accessTtlSeconds(), roles);
    }

    private Claims parseRefresh(String token) {
        Claims claims;
        try {
            claims = jwt.parse(token);
        } catch (JwtException | IllegalArgumentException e) {
            throw new UnauthorizedException("Invalid refresh token");
        }
        if (!"refresh".equals(claims.get("typ", String.class))) {
            throw new UnauthorizedException("Not a refresh token");
        }
        return claims;
    }

    private static UUID jtiOf(Claims claims) {
        try {
            return UUID.fromString(claims.getId());
        } catch (IllegalArgumentException | NullPointerException e) {
            // Tokens issued before rotation existed carry no jti: force re-login.
            throw new UnauthorizedException("Refresh token not recognised; please log in again");
        }
    }
}
