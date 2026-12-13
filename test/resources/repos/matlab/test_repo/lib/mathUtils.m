function varargout = mathUtils(operation, x)
%MATHUTILS Perform common mathematical utility operations.
%   RESULT = MATHUTILS(OPERATION, X) dispatches OPERATION ('factorial',
%   'fibonacci', 'isPrime', or 'stats') on input X.

    switch lower(char(string(operation)))
        case 'factorial'
            varargout{1} = computeFactorial(x);
        case 'fibonacci'
            varargout{1} = computeFibonacci(x);
        case 'isprime'
            varargout{1} = checkPrime(x);
        case 'stats'
            [meanVal, stdVal] = computeStats(x);
            varargout{1} = meanVal;
            varargout{2} = stdVal;
        otherwise
            error('mathUtils:UnsupportedOperation', 'Unsupported operation: %s', char(string(operation)));
    end
end

function f = computeFactorial(n)
%COMPUTEFACTORIAL Compute n! for non-negative integer scalar n.
    validateattributes(n, {'numeric'}, {'scalar', 'integer', 'nonnegative'});
    f = prod(1:double(n));
end

function val = computeFibonacci(n)
%COMPUTEFIBONACCI Compute the n-th Fibonacci number (0-indexed: F(0)=0, F(1)=1).
    validateattributes(n, {'numeric'}, {'scalar', 'integer', 'nonnegative'});
    k = double(n);
    if k == 0
        val = 0;
        return;
    end
    a = 0;
    b = 1;
    for idx = 2:k
        c = a + b;
        a = b;
        b = c;
    end
    val = b;
end

function tf = checkPrime(n)
%CHECKPRIME Return true when integer scalar n >= 2 is prime.
    validateattributes(n, {'numeric'}, {'scalar', 'integer'});
    val = double(n);
    if val < 2
        tf = false;
        return;
    end
    tf = isprime(val);
end

function [meanVal, stdVal] = computeStats(data)
%COMPUTESTATS Compute sample mean and standard deviation of numeric vector data.
    validateattributes(data, {'numeric'}, {'nonempty', 'vector'});
    vals = double(data);
    meanVal = mean(vals);
    stdVal = std(vals);
end
