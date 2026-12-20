package com.innovations.api.exceptions;

import org.springframework.http.HttpStatus;

public class BadRequestException extends PlatformException {
    public BadRequestException(String message) {
        super(HttpStatus.BAD_REQUEST, "bad_request", message);
    }
}
